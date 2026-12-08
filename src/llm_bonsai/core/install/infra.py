"""The cluster and everything installed into it, one method per step.

Every step is idempotent (`helm upgrade --install`, `kubectl apply`), so any of them can be re-run to converge the
cluster on what is in infra/ and the lab config. Each records what it applied (`applied`), which is how `apply`
knows to rerun it.
"""

import base64
import hashlib
import json
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import Any

from llm_bonsai import report
from llm_bonsai.catalog import (
    BROKEN_URL,
    CHAT_BROKEN,
    GATEWAY_NAMESPACE,
    INGRESS_NAMESPACE,
    LAB_NAMESPACES,
    MODELS_NAMESPACE,
    OBSERVABILITY_NAMESPACE,
    OLLAMA_URL,
    PART_OF,
    PART_OF_LABEL,
    PROMETHEUS_PASSWORD_ENV,
)
from llm_bonsai.clients.credentials import WHERE, Credentials, secret
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.lab import Lab
from llm_bonsai.clients.shell import run
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Gpus, HostSettings, Publish, facts_configmap
from llm_bonsai.config.lab_config import PAGES, LabConfig, Ollama
from llm_bonsai.config.location import infra_file
from llm_bonsai.core.install import applied, ingress
from llm_bonsai.core.install import credentials as generated
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Node
from llm_bonsai.models.lab import Chart

OLLAMA = Chart(
    release="ollama",
    chart="ollama",
    repo="https://helm.otwld.com/",
    version="1.96.0",
    namespace=MODELS_NAMESPACE,
    values="ollama/values.yaml",
)
LITELLM = Chart(
    release="litellm",
    chart="oci://ghcr.io/berriai/litellm/chart/litellm",
    version="1.111.0",
    namespace=GATEWAY_NAMESPACE,
    values="litellm/values.yaml",
    wait_timeout="10m",
)
# Cluster-wide prerequisites of the Langfuse chart: the ClickHouse operator renders
# ClickHouseCluster/KeeperCluster CRs and gets its webhook certificates from cert-manager.
CERT_MANAGER = Chart(
    release="cert-manager",
    chart="oci://quay.io/jetstack/charts/cert-manager",
    version="v1.21.3",
    namespace="cert-manager",
    values="cert-manager/values.yaml",
    create_namespace=True,
    wait_timeout="5m",
)
CLICKHOUSE_OPERATOR = Chart(
    release="clickhouse-operator",
    chart="oci://ghcr.io/clickhouse/clickhouse-operator-helm",
    version="0.0.8",
    namespace="clickhouse-operator",
    create_namespace=True,
    wait_timeout="5m",
)
# The release name must be `langfuse`: service names (langfuse-web, ...) derive from it.
LANGFUSE = Chart(
    release="langfuse",
    chart="langfuse",
    repo="https://langfuse.github.io/langfuse-k8s",
    version="2.3.0",
    namespace=OBSERVABILITY_NAMESPACE,
    values="langfuse/values.yaml",
)

# Pinned so the cluster doesn't change with the minikube version, and kubectl's version floor follows it.
KUBERNETES_VERSION = "v1.37.0"
# Where the API server listens inside minikube's node container.
APISERVER_PORT = 8443
GIB = 2**30
SCRAPE_SECRET = "prometheus-litellm"  # noqa: S105 (a Secret's name, not a password)

# Where minikube's storage-provisioner keeps each volume: <root><namespace>/<claim name>.
HOSTPATH_ROOT = "/tmp/hostpath-provisioner/"  # noqa: S108 (a path on the node, not a local temp file)


def orphaned_volumes(volumes: Iterable[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Names of the PVs once claimed from the platform's namespaces, and the node directories holding their data.

    Only meaningful after every claim in those namespaces is deleted. minikube's provisioner
    stamps each PV with an identity it picks at random on startup and deletes only PVs carrying
    its current one, so after a restart a deleted claim leaves its PV Released and its data on
    the node. A new claim with the same name gets the same directory, stale data included.
    """
    names: list[str] = []
    paths: list[str] = []
    for volume in volumes:
        if volume["spec"].get("claimRef", {}).get("namespace") not in LAB_NAMESPACES:
            continue
        names.append(volume["metadata"]["name"])
        path = volume["spec"].get("hostPath", {}).get("path", "")
        if path.startswith(HOSTPATH_ROOT):
            paths.append(path)
    return names, paths


def cluster_args(profile: str, host: HostSettings, new: bool = True) -> list[str]:
    """`minikube start`'s arguments, from the host config. With [publish], Docker publishes the ingress and the
    API server on every interface of the lab host; minikube only publishes ports when it creates the cluster.
    The GPU's flags go only to a `new` cluster: they change its container runtime, which an existing one keeps."""
    cluster = host.cluster
    args = [
        # kindnet enforces NetworkPolicies (infra/network-policies.yaml); minikube's default CNI may not.
        "start", "-p", profile, "--driver=docker", "--cni=kindnet", f"--kubernetes-version={KUBERNETES_VERSION}",
        f"--cpus={cluster.cpus}", f"--memory={cluster.memory_gib}g", f"--disk-size={cluster.disk_gb}g",
    ]  # fmt: skip
    if host.publish is not None:
        args += [
            f"--ports={host.publish.https}:{ingress.NODE_PORT}",
            f"--ports={host.publish.kubernetes}:{APISERVER_PORT}",
        ]
    if new and cluster.gpus == "nvidia":
        # minikube hands the node GPUs only on the Docker container runtime, and enables NVIDIA's device plugin,
        # which advertises them as nvidia.com/gpu. A cluster without a GPU keeps minikube's default runtime.
        args += ["--gpus=nvidia", "--container-runtime=docker"]
    return args


def create_cluster(profile: str, host: HostSettings) -> None:
    """Create the cluster, or start the existing one as it was created."""
    run("minikube", *cluster_args(profile, host, new=not container_exists(profile)), capture=False)
    run("minikube", "addons", "enable", "metrics-server", "-p", profile, capture=False)


def container_exists(profile: str) -> bool:
    try:
        run("docker", "container", "inspect", "-f", "{{.Id}}", profile)
    except LabError:
        return False  # no such container, or Docker down: minikube says which
    return True


def published_on(profile: str, container_port: int) -> set[int]:
    """The host ports Docker publishes a container port on, to every interface."""
    try:
        bindings = run("docker", "port", profile, f"{container_port}/tcp")
    except LabError as error:
        if "No public port" not in str(error):
            raise  # Docker down, or the container missing: not something to record
        return set()
    return ingress.published_ports(bindings)


def memory_cap_gib(profile: str) -> int | None:
    """The memory limit Docker holds the cluster's container to, in GiB; None when it has none."""
    limit = int(run("docker", "inspect", "-f", "{{.HostConfig.Memory}}", profile).strip() or 0)
    return limit // GIB if limit else None


def gpus_of(profile: str) -> Gpus:
    """Whether Docker gives the cluster's container the GPUs: minikube asks for them only when it creates it."""
    # `docker run --gpus` records a device request whose capabilities include "gpu".
    capabilities = "{{range .HostConfig.DeviceRequests}}{{range .Capabilities}}{{range .}}{{.}} {{end}}{{end}}{{end}}"
    return "nvidia" if "gpu" in run("docker", "inspect", "-f", capabilities, profile).split() else "none"


def observed(
    wanted: HostSettings, memory_gib: int | None, gpus: Gpus, https: set[int], kubernetes: set[int]
) -> HostSettings:
    """What the lab host's cluster runs, as Docker shows it. Docker caps the memory, passes the GPUs and publishes
    the ports; the CPUs and disk are minikube settings it doesn't enforce, so they're recorded as host.toml asks."""

    def pick(found: set[int], asked: int | None) -> int | None:
        return asked if asked in found else min(found, default=None)

    asked = wanted.publish
    https_port = pick(https, asked.https if asked else None)
    kubernetes_port = pick(kubernetes, asked.kubernetes if asked else None)
    memory_gib = memory_gib or wanted.cluster.memory_gib
    cluster = wanted.cluster.model_copy(update={"memory_gib": memory_gib, "gpus": gpus})
    publish = (
        Publish(domain=asked.domain, https=https_port, kubernetes=kubernetes_port)
        if asked and https_port and kubernetes_port
        else None  # without [publish], there's no domain to reach published ports on
    )
    return HostSettings(cluster=cluster, publish=publish)


def differences(wanted: HostSettings, found: HostSettings) -> list[str]:
    """What host.toml asks for that the existing cluster doesn't have: it applies to a new cluster only."""
    said: list[str] = []
    if wanted.cluster.memory_gib != found.cluster.memory_gib:
        said.append(
            f"asks for {wanted.cluster.memory_gib} GiB of memory, but the cluster has {found.cluster.memory_gib}"
        )
    if wanted.cluster.gpus != found.cluster.gpus:
        said.append(f'asks for gpus = "{wanted.cluster.gpus}", but the cluster has "{found.cluster.gpus}"')
    if wanted.publish != found.publish:

        def ports(publish: Publish | None) -> str:
            return f"HTTPS on {publish.https} and the Kubernetes API on {publish.kubernetes}" if publish else "nothing"

        said.append(f"publishes {ports(wanted.publish)}, but the cluster publishes {ports(found.publish)}")
    return said


def delete_cluster(profile: str) -> None:
    run("minikube", "delete", "-p", profile, capture=False)


def foreign_namespaces(namespaces: Iterable[dict[str, Any]]) -> list[str]:
    """The platform's namespaces that exist but weren't created by llm-bonsai, so teardown must not empty them."""
    return [
        namespace["metadata"]["name"]
        for namespace in namespaces
        if namespace["metadata"]["name"] in LAB_NAMESPACES
        and namespace["metadata"].get("labels", {}).get(PART_OF_LABEL) != PART_OF
    ]


# Always set, whatever the lab config says. Requests served at once per model, the rest queue: the load test relies
# on it. And kept loaded for a day instead of Ollama's 5 minutes, so the demos don't measure cold starts.
OLLAMA_ENV = {"OLLAMA_NUM_PARALLEL": "2", "OLLAMA_KEEP_ALIVE": "24h"}


def ollama_env(settings: Ollama) -> dict[str, str]:
    """Ollama's environment: the fixed part, then the lab config's [ollama] settings it sets."""
    env = dict(OLLAMA_ENV)
    if settings.max_loaded_models is not None:
        env["OLLAMA_MAX_LOADED_MODELS"] = str(settings.max_loaded_models)
    if settings.context_length is not None:
        env["OLLAMA_CONTEXT_LENGTH"] = str(settings.context_length)
    if settings.kv_cache_type is not None:
        env["OLLAMA_KV_CACHE_TYPE"] = settings.kv_cache_type
        if settings.kv_cache_type != "f16":
            # llama.cpp quantizes the V cache only with flash attention, which Ollama leaves on auto unless told.
            env["OLLAMA_FLASH_ATTENTION"] = "1"
    return env


GPU_RESOURCE = "nvidia.com/gpu"  # what NVIDIA's device plugin advertises, and the chart's gpu values request


def ollama_values(config: LabConfig, gpus: Gpus) -> dict[str, Any]:
    """What the lab config and the lab host set in the Ollama chart: the models to pull, the memory to hold them,
    Ollama's environment, and the GPU when the cluster has one. A list in an overlay replaces the chart's, so the
    whole of extraEnv is here."""
    tags = list(dict.fromkeys(group.ollama for group in config.models if group.ollama))  # in order, each once
    env = [{"name": name, "value": value} for name, value in ollama_env(config.ollama).items()]
    ollama: dict[str, Any] = {"models": {"pull": tags}}
    if gpus == "nvidia":
        ollama["gpu"] = {"enabled": True, "type": "nvidia", "number": 1}  # requests one GPU_RESOURCE
    return {
        "ollama": ollama,
        "resources": {"limits": {"memory": config.ollama.memory_limit}},
        "extraEnv": env,
    }


PROVIDER_KEYS_CHECKSUM = "llm-bonsai/provider-keys"


def litellm_values(config: LabConfig) -> dict[str, Any]:
    """What the lab config sets in the gateway: its model groups, plus chat-broken falling back to the
    default chat one. Lists replace the chart's own, so these are the gateway's whole model list."""
    model_list: list[dict[str, Any]] = []
    for group in config.models:
        if group.ollama is None:
            # The key is read from the gateway's environment (litellm-providers), never written into its config.
            params = {"model": f"{group.provider}/{group.model}", "api_key": f"os.environ/{group.key}"}
        else:
            provider = "ollama_chat" if group.kind == "chat" else "ollama"
            params = {"model": f"{provider}/{group.ollama}", "api_base": OLLAMA_URL}
        entry: dict[str, Any] = {"model_name": group.name, "litellm_params": params}
        info: dict[str, Any] = {}
        if group.price:
            info |= {"input_cost_per_token": group.price.input, "output_cost_per_token": group.price.output}
        if group.kind == "embed":
            info["mode"] = "embedding"  # what its health check sends (`status --models`); a chat request would fail
        if info:
            entry["model_info"] = info
        model_list.append(entry)
    default_chat = config.first("chat")
    # Points at nothing on purpose, to demonstrate fallbacks. Fail fast, no retries.
    model_list.append(
        {
            "model_name": CHAT_BROKEN,
            "litellm_params": {
                "model": f"ollama_chat/{default_chat.ollama}",
                "api_base": BROKEN_URL,
                "timeout": 5,
                "num_retries": 0,
            },
        }
    )
    proxy_config = {"model_list": model_list, "router_settings": {"fallbacks": [{CHAT_BROKEN: [default_chat.name]}]}}
    return {"gateway": {"config": {"proxy_config": proxy_config}}}


def content_hash(relative: str) -> str:
    """A file under infra/ by what it says, not how it's written up: blank lines and whole-line comments don't count,
    so a reworded comment doesn't make `apply` rerun a step. A `#` line inside a block scalar would be missed too: the
    only one today, Prometheus's config, reads it as a comment as well."""
    lines = infra_file(relative).read_text().splitlines()
    content = "\n".join(line for line in lines if line.strip() and not line.lstrip().startswith("#"))
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def release_inputs(chart: Chart, overlay: dict[str, Any]) -> dict[str, Any]:
    """What a Helm step applies, as `apply` compares it: the pinned chart, the values file it ships with (by
    hash), and the overlay generated from the lab config. A new llm-bonsai that moves any of them counts too."""
    shipped = content_hash(chart.values) if chart.values else None
    return {"chart": f"{chart.chart}@{chart.version}", "values": shipped, "overlay": overlay}


def litellm_inputs(config: LabConfig, credentials: Credentials) -> dict[str, Any]:
    """What the litellm step applies: the release, and the providers' keys by checksum (a missing one as empty), since
    the gateway reads them only when it starts. Never their values."""
    names = sorted({group.key for group in config.models if group.key})
    keys = generated.checksum({name: credentials.find(name) or "" for name in names})
    return {**release_inputs(LITELLM, litellm_values(config)), "provider_keys": keys}


def manifest_inputs(*files: str) -> dict[str, Any]:
    """What a step that applies plain manifests applies, as `apply` compares it: each file, by hash. A new
    llm-bonsai with another image digest counts as a change."""
    return {name: content_hash(name) for name in files}


NAMESPACES = ("namespaces.yaml", "network-policies.yaml")
POSTGRES, VALKEY, PROMETHEUS = "postgres/postgres.yaml", "valkey/valkey.yaml", "prometheus/prometheus.yaml"


def secrets_inputs(credentials: Credentials) -> dict[str, Any]:
    """What the secrets step applies: the generated credentials, by checksum, so one that's missing (or imported)
    counts as a change; never their values."""
    values = {name: credentials.find(name) or "" for name in generated.GENERATORS}
    return {"credentials": generated.checksum(values)}


def ingress_inputs(access: Access) -> dict[str, Any]:
    """What the ingress step applies: whether the lab host publishes, on which name and port, and Traefik."""
    if access.publish is None:
        return {"publish": None}
    return {
        "publish": access.publish.model_dump(),
        "traefik": release_inputs(ingress.TRAEFIK, ingress.traefik_values()),
    }


def langfuse_values(access: Access) -> dict[str, Any]:
    """The one URL Langfuse's login works on, from the lab config's domain and what the lab host publishes."""
    return {"langfuse": {"nextauth": {"url": access.langfuse_url}}}


class Installer:
    def __init__(self, kube: Kube, credentials: Credentials) -> None:
        self._kube = kube
        self._credentials = credentials

    @classmethod
    def of(cls, lab: Lab) -> "Installer":
        return cls(lab.kube, lab.credentials)

    @staticmethod
    def _applied(kubectl_output: str) -> None:
        report.console.print(kubectl_output, end="", style="dim", soft_wrap=True)

    def _wait_ready(self, namespace: str, timeout_s: int = 600, quiet: bool = False) -> None:
        def waiting(workload: str, seconds_left: int) -> None:
            report.progress(f"waiting for {namespace}/{workload} (up to {seconds_left}s)…")

        if quiet:
            self._kube.wait_ready(namespace, timeout_s)
            return
        count = self._kube.wait_ready(namespace, timeout_s, on_wait=waiting)
        report.line(("✓ ", "green"), f"all {count} workloads in {namespace} are ready")

    def install_namespaces(self) -> None:
        """The platform's namespaces, and who may connect to the pods in each."""
        for name in NAMESPACES:
            self._applied(self._kube.apply_file(name))
        applied.record(self._kube, "namespaces", manifest_inputs(*NAMESPACES))

    def install_secrets(self, force: bool = False) -> None:
        missing = [
            name for name in self._credentials.missing(generated.GENERATORS) if name not in generated.ADDABLE_LATER
        ]
        if missing and not force:
            self._refuse_to_replace(missing)
        added = self._credentials.fill_missing(generated.GENERATORS)
        report.line((f"{WHERE}: ", "bold"), f"added {', '.join(added)}" if added else "nothing to add (all present)")
        self._applied(self._kube.apply_objects(generated.kubernetes_secrets(self._credentials)))
        applied.record(self._kube, "secrets", secrets_inputs(self._credentials))

    def _refuse_to_replace(self, missing: list[str]) -> None:
        """New passwords for a platform that already has its databases wouldn't match the ones they started with."""
        found = [
            f"{namespace}/{name}"
            for name, namespace in generated.PERSISTED_SECRETS
            if self._kube.kubectl("get", "secret", name, "--ignore-not-found", "-o", "name", namespace=namespace)
        ]
        if found:
            raise LabError(
                f"the platform's credentials ({WHERE}) lack {len(missing)} generated values, but the cluster "
                f"already has {', '.join(found)}: new passwords wouldn't match the ones its databases started with. "
                "`llm-bonsai credentials import FILE` restores them from a backup; or wipe the platform with "
                "`llm-bonsai teardown` first. `llm-bonsai credentials generate --force` writes new ones anyway."
            )

    def install_ollama(self, config: LabConfig, gpus: Gpus) -> None:
        if gpus == "nvidia":
            self._require_gpu()
        values = ollama_values(config, gpus)
        self._kube.helm_upgrade(OLLAMA, overlay=values)
        self._wait_ready(MODELS_NAMESPACE, timeout_s=900)
        applied.record(self._kube, "ollama", release_inputs(OLLAMA, values))

    def _require_gpu(self) -> None:
        """Ollama asks for nvidia.com/gpu: without a node that advertises it, its pod would wait unscheduled until
        the step timed out."""
        nodes = [Node.model_validate(node) for node in self._kube.kubectl_json("get", "nodes")["items"]]
        if not any(node.status.allocatable.get(GPU_RESOURCE, "0") != "0" for node in nodes):
            raise LabError(
                f"the cluster was created with the GPU, but no node advertises {GPU_RESOURCE}, so Ollama's pod "
                "couldn't start: check that minikube's NVIDIA device plugin runs "
                "(`kubectl -n kube-system get pods | grep nvidia`), and that `nvidia-smi` works on the lab host"
            )

    def install_postgres(self) -> None:
        self._applied(self._kube.apply_file(POSTGRES))
        self._kube.rollout_status("statefulset/postgres", GATEWAY_NAMESPACE, timeout_s=180)
        applied.record(self._kube, "postgres", manifest_inputs(POSTGRES))

    def install_valkey(self) -> None:
        self._applied(self._kube.apply_file(VALKEY))
        self._kube.rollout_status("deployment/valkey", GATEWAY_NAMESPACE, timeout_s=120)
        applied.record(self._kube, "valkey", manifest_inputs(VALKEY))

    def install_cert_manager(self) -> None:
        self._kube.helm_upgrade(CERT_MANAGER)
        self._kube.wait_for_crds("certificates.cert-manager.io", "issuers.cert-manager.io")
        applied.record(self._kube, "cert-manager", release_inputs(CERT_MANAGER, {}))

    def install_clickhouse_operator(self) -> None:
        self._kube.helm_upgrade(CLICKHOUSE_OPERATOR)
        self._kube.wait_for_crds("clickhouseclusters.clickhouse.com", "keeperclusters.clickhouse.com")
        applied.record(self._kube, "clickhouse-operator", release_inputs(CLICKHOUSE_OPERATOR, {}))

    def install_langfuse(self, access: Access) -> None:
        values = langfuse_values(access)
        self._kube.helm_upgrade(LANGFUSE, overlay=values)
        self._wait_ready(OBSERVABILITY_NAMESPACE, timeout_s=900)
        applied.record(self._kube, "langfuse", release_inputs(LANGFUSE, values))

    def record_host(self, host: HostSettings) -> HostSettings:
        """Record what the lab host's cluster runs and publishes, as Docker shows it, for every workstation to
        read; on the lab host. What host.toml asks for and an existing cluster lacks is a warning, not a fact."""
        profile = self._kube.location.minikube_profile
        https, kubernetes = published_on(profile, ingress.NODE_PORT), published_on(profile, APISERVER_PORT)
        found = observed(host, memory_cap_gib(profile), gpus_of(profile), https, kubernetes)
        if host.publish is None and (https or kubernetes):
            ports = " and ".join(str(port) for port in sorted(https | kubernetes))
            report.warning(
                f"host.toml has no [publish], but the cluster still publishes {ports} on every interface. "
                "Nothing is served there once `apply` removes the Ingresses, but the Kubernetes API still "
                "answers: `llm-bonsai host down`, `host up` and `apply` close them.",
            )
        for difference in differences(host, found):
            report.warning(
                f"host.toml {difference}. It applies to a new cluster only: `llm-bonsai host down`, "
                "`host up` and `apply`, which deletes the lab's data.",
            )
        self._applied(self._kube.apply_objects([facts_configmap(found)]))
        return found

    def install_ingress(self, access: Access) -> None:
        """With network exposure, Traefik, the platform's CA and an Ingress per page; with local exposure, the
        Ingresses removed, so nothing is served even if the cluster publishes a port."""
        if not access.network:
            report.note(f"exposure is local: {self.remove_ingresses().strip()}")
            applied.record(self._kube, "ingress", ingress_inputs(access))
            return
        self._kube.helm_upgrade(ingress.TRAEFIK, overlay=ingress.traefik_values())
        self._reissue_for_another_domain(access)
        self._applied(self._kube.apply_objects(ingress.ca_objects(access)))
        self._wait_for_certificate(ingress.CA_CERTIFICATE)
        self._applied(self._kube.apply_objects([ingress.pages_certificate(access)]))
        self._wait_for_certificate(ingress.TLS_CERTIFICATE)
        password = self._credentials.find(PROMETHEUS_PASSWORD_ENV)
        if password is None:
            password = generated.password()
            self._credentials.set(PROMETHEUS_PASSWORD_ENV, password)
        self._applied(self._kube.apply_objects(ingress.ingress_objects(access, password)))
        ca = self.save_ca()
        applied.record(self._kube, "ingress", ingress_inputs(access))
        for page in PAGES:
            report.line(("✓ ", "green"), access.url(page))
        report.note(f"Signed by the platform's CA, saved to {ca}: trust it on the machines that open these pages.")

    def _reissue_for_another_domain(self, access: Access) -> None:
        installed = self._kube.kubectl(
            "get",
            "certificate",
            ingress.CA_CERTIFICATE,
            "--ignore-not-found",
            "-o",
            "json",
            namespace=INGRESS_NAMESPACE,
        )
        if not installed or not ingress.ca_for_another_domain(json.loads(installed), access):
            return
        names = [ingress.CA_CERTIFICATE, ingress.TLS_CERTIFICATE]  # each Secret shares its Certificate's name
        self._applied(
            self._kube.kubectl("delete", "certificate", *names, "--ignore-not-found", namespace=INGRESS_NAMESPACE)
        )
        self._applied(self._kube.kubectl("delete", "secret", *names, "--ignore-not-found", namespace=INGRESS_NAMESPACE))
        report.note(f"a new CA for {access.domain}: trust the new {ingress.CA_FILE} wherever you trusted the old one")

    def _wait_for_certificate(self, name: str) -> None:
        # kubectl ignores a Ready condition from an older generation, so a changed spec waits for its reissue.
        self._kube.kubectl(
            "wait", "--for=condition=Ready", f"certificate/{name}", "--timeout=120s", namespace=INGRESS_NAMESPACE
        )

    def save_ca(self) -> Path:
        """The platform CA's certificate, in the lab home: public, and what clients need to trust the pages."""
        found = self._kube.kubectl_json("get", "secret", ingress.CA_CERTIFICATE, namespace=INGRESS_NAMESPACE)
        path = self._kube.location.home / ingress.CA_FILE
        path.write_bytes(base64.b64decode(found["data"]["tls.crt"]))
        return path

    def remove_ingresses(self) -> str:
        """Delete what `install_ingress` made in the platform's namespaces; Traefik and the CA stay."""
        if not self._kube.kubectl("get", "ingress", "-l", ingress.SELECTOR, "--all-namespaces", "-o", "name"):
            return "no ingresses to remove\n"
        kinds = ["ingress", "secret", ingress.MIDDLEWARE_CRD]  # Ingresses exist, so Traefik's CRD does too
        return self._kube.kubectl("delete", ",".join(kinds), "-l", ingress.SELECTOR, "--all-namespaces")

    def install_prometheus(self, scrape_key: str) -> None:
        """Optional: `[prometheus] enabled` in the lab config. The gateway must be up to issue `scrape_key`."""
        self._applied(self._kube.apply_objects([secret(SCRAPE_SECRET, OBSERVABILITY_NAMESPACE, {"key": scrape_key})]))
        self._applied(self._kube.apply_file(PROMETHEUS))
        self._kube.rollout_status("deployment/prometheus", OBSERVABILITY_NAMESPACE, timeout_s=180)
        applied.record(self._kube, "prometheus", manifest_inputs(PROMETHEUS))

    def remove_prometheus(self) -> None:
        """Once the lab config turns it off. Its metrics live in the pod (an emptyDir): nothing else to keep. The scrape
        key stays on the gateway, where it only reaches /metrics, for when it's turned on again."""
        self._applied(self._kube.kubectl("delete", "--ignore-not-found", "-f", str(infra_file(PROMETHEUS))))
        self._applied(
            self._kube.kubectl(
                "delete", "secret", SCRAPE_SECRET, "--ignore-not-found", namespace=OBSERVABILITY_NAMESPACE
            )
        )
        applied.forget(self._kube, "prometheus")

    def install_litellm(self, config: LabConfig, set_values: Iterable[str] = (), quiet: bool = False) -> None:
        """Postgres must be up first: migrations run as a pre-install hook.

        `set_values` are one-off `helm --set` overrides on top of values.yaml; a later run
        without them puts the gateway back to normal.
        """
        # Fails fast on a platform older than the UI's login: its pod wouldn't start without the Secret.
        if not self._kube.kubectl(
            "get", "secret", generated.UI_SECRET, "--ignore-not-found", "-o", "name", namespace=GATEWAY_NAMESPACE
        ):
            raise LabError(
                f"{GATEWAY_NAMESPACE}/{generated.UI_SECRET}, the LiteLLM UI's login, is missing; "
                "run `llm-bonsai apply` first"
            )
        keys = generated.provider_keys(self._credentials, config)
        self._applied(self._kube.apply_objects([keys]))
        values = litellm_values(config)
        # The keys' checksum on the pod: the gateway reads its environment only when it starts, so a changed key
        # must roll it.
        checksum = {"podAnnotations": {PROVIDER_KEYS_CHECKSUM: generated.checksum(keys["data"])}}
        overlay = {"gateway": {**values["gateway"], **checksum}}
        if set_values:  # overridden: what runs isn't the lab config's, so `apply` puts it back
            applied.forget(self._kube, "litellm")  # first, in case the upgrade fails or is interrupted midway
        self._kube.helm_upgrade(LITELLM, set_values, overlay=overlay, show_output=not quiet)
        self._wait_ready(GATEWAY_NAMESPACE, quiet=quiet)
        if not set_values:
            applied.record(self._kube, "litellm", litellm_inputs(config, self._credentials))

    def uninstall(self) -> None:
        """Remove the platform's releases and data, keeping the cluster and its cluster-wide
        prerequisites (cert-manager, the ClickHouse operator, Traefik and the platform's CA). Missing pieces
        are skipped.

        Refuses to start if a namespace it would empty wasn't created by llm-bonsai.
        """
        # All of them: named ones with --ignore-not-found print nothing at all when none exist.
        foreign = foreign_namespaces(self._kube.kubectl_json("get", "namespaces")["items"])
        if foreign:
            raise LabError(
                f"namespace {', '.join(foreign)} wasn't created by llm-bonsai (no {PART_OF_LABEL}={PART_OF} label), "
                "so teardown won't delete its data. If it is this platform's, label it with "
                "`llm-bonsai apply --only namespaces --force`."
            )
        helm, kubectl = self._kube.helm, self._kube.kubectl
        manifests = [str(infra_file(f)) for f in (VALKEY, POSTGRES)]
        prometheus = str(infra_file(PROMETHEUS))
        steps: list[Callable[[], str]] = [
            self.remove_ingresses,
            partial(kubectl, "delete", "--ignore-not-found", "-f", prometheus),
            partial(helm, "uninstall", LANGFUSE.release, "-n", LANGFUSE.namespace, "--wait"),
            partial(kubectl, "delete", "pvc", "--all", namespace=OBSERVABILITY_NAMESPACE),
            partial(helm, "uninstall", LITELLM.release, "-n", LITELLM.namespace),
            partial(kubectl, "delete", "--ignore-not-found", "-f", manifests[0], "-f", manifests[1]),
            partial(kubectl, "delete", "pvc", "--all", namespace=GATEWAY_NAMESPACE),
            partial(helm, "uninstall", OLLAMA.release, "-n", OLLAMA.namespace),
            partial(kubectl, "delete", "pvc", "--all", namespace=MODELS_NAMESPACE),
            self.delete_orphaned_volumes,
        ]
        applied.forget(self._kube)  # nothing the steps applied stays, so `apply` must not believe it does
        skipped = False
        for step in steps:
            try:
                report.console.print(step(), end="", soft_wrap=True)
            except LabError as error:
                report.note(f"skipped: {error}")
                skipped = True
        if skipped:
            report.note("kept the database Secrets: some of the data they protect may still be there")
            return
        # Their passwords belonged to the data just deleted, so the next `apply` may write new ones.
        for name, namespace in generated.PERSISTED_SECRETS:
            report.console.print(
                kubectl("delete", "secret", name, "--ignore-not-found", namespace=namespace), end="", soft_wrap=True
            )

    def delete_orphaned_volumes(self) -> str:
        """Delete what the provisioner may have left behind (see `orphaned_volumes`)."""
        names, paths = orphaned_volumes(self._kube.kubectl_json("get", "pv")["items"])
        if not names:
            return "no volumes left behind\n"
        self._kube.kubectl("delete", "pv", "--ignore-not-found", *names)
        if paths and not self._kube.location.on_lab_host:
            return (
                f"deleted {len(names)} leftover volumes; their {len(paths)} data directories stay on the node, "
                "which only `llm-bonsai teardown` on the lab host can reach\n"
            )
        if paths:
            run("minikube", "ssh", "-p", self._kube.location.minikube_profile, "--", "sudo", "rm", "-rf", *paths)
        return f"deleted {len(names)} leftover volumes and {len(paths)} data directories on the node\n"
