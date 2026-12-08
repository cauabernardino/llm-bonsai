import base64
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fakes import credentials as held

from llm_bonsai.catalog import LAB_NAMESPACES
from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Cluster, HostSettings, Publish
from llm_bonsai.config.lab_config import LabConfig, ModelGroup, Ollama, Ports, Price
from llm_bonsai.config.location import INFRA, LabLocation, infra_file, lab_home
from llm_bonsai.core import remote
from llm_bonsai.core.install import applied, infra, ingress
from llm_bonsai.core.install import credentials as generated
from llm_bonsai.core.install.credentials import GENERATORS
from llm_bonsai.errors import LabError
from llm_bonsai.models.lab import Chart

# Built at import, before conftest's fixtures: a lab home that can't exist, so a real one is never read.
KUBE = Kube(LabLocation(home=Path("/nonexistent/llm-bonsai-home"), kube_context="lab-ctx"))
LAN = Publish(domain="bonsai.lan")
NETWORK = Access(publish=LAN)


def test_upgrade_args_for_a_repo_chart_with_values_and_overrides() -> None:
    chart = Chart(
        release="ollama",
        chart="ollama",
        version="1.0.0",
        namespace="models",
        repo="https://example.test/",
        values="ollama/values.yaml",
        wait_timeout="10m",
    )
    assert KUBE.upgrade_args(chart, ["a=1", "b="]) == [
        "upgrade", "--install", "ollama", "ollama", "--version", "1.0.0", "-n", "models",
        "--repo", "https://example.test/", "-f", str(INFRA / "ollama/values.yaml"),
        "--wait", "--timeout", "10m", "--set", "a=1", "--set", "b=",
    ]  # fmt: skip


def test_an_overlay_from_the_lab_config_comes_between_the_values_file_and_the_overrides() -> None:
    chart = Chart(
        release="langfuse", chart="langfuse", version="2", namespace="observability", values="langfuse/values.yaml"
    )
    args = KUBE.upgrade_args(chart, ["a=1"], values_on_stdin=True)
    assert args[args.index("-f") :] == ["-f", str(INFRA / "langfuse/values.yaml"), "-f", "-", "--set", "a=1"]


def test_langfuse_is_installed_for_the_url_it_is_reached_on() -> None:
    access = Access(Ports(langfuse=3100))
    assert infra.langfuse_values(access) == {"langfuse": {"nextauth": {"url": "http://localhost:3100"}}}
    assert infra.langfuse_values(Access()) == {"langfuse": {"nextauth": {"url": "http://localhost:3000"}}}
    assert infra.langfuse_values(NETWORK) == {"langfuse": {"nextauth": {"url": "https://langfuse.bonsai.lan:8443"}}}


def test_upgrade_args_for_an_oci_chart_creating_its_namespace() -> None:
    chart = Chart(release="x", chart="oci://registry/x", version="v2", namespace="x", create_namespace=True)
    assert KUBE.upgrade_args(chart) == [
        "upgrade", "--install", "x", "oci://registry/x", "--version", "v2", "-n", "x", "--create-namespace",
    ]  # fmt: skip


def test_kubectl_is_pinned_to_the_lab_context() -> None:
    assert KUBE.kubectl_argv("gateway") == ["kubectl", "--context", "lab-ctx", "-n", "gateway"]


def test_context_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "other")
    assert LabLocation.from_environment().kube_context == "other"


def test_every_infra_file_ships_inside_the_package() -> None:
    charts = [
        infra.OLLAMA,
        infra.LITELLM,
        infra.CERT_MANAGER,
        infra.CLICKHOUSE_OPERATOR,
        infra.LANGFUSE,
        ingress.TRAEFIK,
    ]
    manifests = [
        "namespaces.yaml",
        "network-policies.yaml",
        "postgres/postgres.yaml",
        "valkey/valkey.yaml",
        "prometheus/prometheus.yaml",
    ]
    for relative in [*(chart.values for chart in charts if chart.values), *manifests]:
        assert infra_file(relative).is_relative_to(INFRA)


def test_missing_infra_file_says_to_reinstall() -> None:
    with pytest.raises(LabError, match="reinstall"):
        infra_file("nope.yaml")


def test_lab_home_prefers_llm_bonsai_home(tmp_path: Path) -> None:
    assert lab_home({"LLM_BONSAI_HOME": str(tmp_path)}) == tmp_path


def test_lab_home_is_the_config_dir_unless_llm_bonsai_home_says_otherwise(tmp_path: Path) -> None:
    # Even when running from a checkout: development points LLM_BONSAI_HOME at it.
    assert lab_home({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "llm-bonsai"
    assert lab_home({}) == Path.home() / ".config" / "llm-bonsai"


def volume(name: str, namespace: str, path: str | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {"claimRef": {"namespace": namespace, "name": "claim"}}
    if path is not None:
        spec["hostPath"] = {"path": path}
    return {"metadata": {"name": name}, "spec": spec}


def test_orphaned_volumes_are_the_lab_namespaces_pvs_and_their_minikube_directories() -> None:
    volumes = [
        volume("ollama", "models", "/tmp/hostpath-provisioner/models/ollama"),
        volume("keeper", "observability", "/tmp/hostpath-provisioner/observability/keeper"),
        volume("other-app", "default", "/tmp/hostpath-provisioner/default/data"),
        volume("not-hostpath", "gateway"),
        volume("outside-root", "gateway", "/var/lib/data"),
        {"metadata": {"name": "unclaimed"}, "spec": {"hostPath": {"path": "/tmp/hostpath-provisioner/x"}}},
    ]
    assert infra.orphaned_volumes(volumes) == (
        ["ollama", "keeper", "not-hostpath", "outside-root"],
        ["/tmp/hostpath-provisioner/models/ollama", "/tmp/hostpath-provisioner/observability/keeper"],
    )


def namespace(name: str, labels: dict[str, str] | None = None) -> dict[str, Any]:
    return {"metadata": {"name": name, **({"labels": labels} if labels is not None else {})}}


def test_teardown_only_empties_namespaces_llm_bonsai_created() -> None:
    owned = namespace("gateway", {"app.kubernetes.io/part-of": "llm-bonsai"})
    unlabelled = namespace("observability")
    someone_elses = namespace("observability", {"app.kubernetes.io/part-of": "their-stack"})
    assert infra.foreign_namespaces([owned]) == []
    assert infra.foreign_namespaces([owned, unlabelled]) == ["observability"]
    assert infra.foreign_namespaces([someone_elses]) == ["observability"]
    assert infra.foreign_namespaces([namespace("default")]) == []


def test_namespaces_yaml_creates_exactly_the_lab_namespaces_with_its_label() -> None:
    documents = infra_file("namespaces.yaml").read_text().split("\n---\n")
    names = [re.search(r"^  name: (\S+)$", document, re.MULTILINE) for document in documents]
    assert [match.group(1) for match in names if match] == list(LAB_NAMESPACES)
    assert all("app.kubernetes.io/part-of: llm-bonsai" in document for document in documents)


def test_a_policy_covers_every_pod_in_each_lab_namespace_and_none_admits_everyone() -> None:
    text = infra_file("network-policies.yaml").read_text()
    covering_every_pod = {
        match.group(1)
        for document in text.split("\n---\n")
        if "\n  podSelector: {}\n  policyTypes: [Ingress]\n" in document
        for match in [re.search(r"^  namespace: (\S+)$", document, re.MULTILINE)]
        if match
    }
    assert covering_every_pod == set(LAB_NAMESPACES)
    # An empty peer (`- {}`) or an ingress rule without `from` would admit any source.
    assert not re.search(r"^\s+- \{\}$", text, re.MULTILINE)
    assert text.count("  ingress:\n    - from:") == text.count("  ingress:\n")


def test_manifests_only_use_the_lab_namespaces() -> None:
    for relative in ("postgres/postgres.yaml", "valkey/valkey.yaml", "prometheus/prometheus.yaml"):
        used = set(re.findall(r"^\s+namespace: (\S+)$", infra_file(relative).read_text(), re.MULTILINE))
        assert used and used <= set(LAB_NAMESPACES), relative


def test_the_lab_uses_its_own_minikube_profile_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_BONSAI_CONTEXT", raising=False)
    location = LabLocation.from_environment()
    assert location.kube_context == location.minikube_profile == "llm-bonsai"


def test_every_minikube_command_names_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def record(*cmd: str, **kwargs: object) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr(infra, "run", record)
    infra.create_cluster("lab", HostSettings())
    infra.delete_cluster("lab")
    minikube = [call for call in calls if call[0] == "minikube"]
    assert len(minikube) == 3 and all(call[call.index("-p") + 1] == "lab" for call in minikube)
    assert all(call[-1] == "lab" for call in calls if call[0] == "docker")  # whether the cluster exists


def test_a_missing_context_points_at_setup_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    def contexts(*cmd: str, **kwargs: object) -> str:
        return "minikube\nkind-dev\n"

    monkeypatch.setattr("llm_bonsai.clients.kube.run", contexts)
    kube = Kube(KUBE.location)  # a fresh one: KUBE remembers finding its context in earlier tests
    with pytest.raises(LabError, match="host up") as raised:
        kube.require_context()
    assert "LLM_BONSAI_CONTEXT=minikube" in str(raised.value)


class FakeCluster:
    """Answers the kubectl and helm calls of the secrets step and `teardown`: the named Secrets exist, nothing
    else does, and any command naming a release in `failing` fails."""

    def __init__(self, *secrets: str, failing: tuple[str, ...] = ()) -> None:
        self.secrets = set(secrets)
        self.failing = failing
        self.applied = False
        self.calls: list[tuple[str, ...]] = []

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        self.calls.append(cmd)
        if cmd[1:3] == ("config", "get-contexts"):
            return "lab-ctx\n"
        if any(release in cmd for release in self.failing):
            raise LabError(f"{cmd[0]} failed")
        if "apply" in cmd:
            self.applied = True
            return ""
        if "secret" in cmd:
            name = cmd[cmd.index("secret") + 1]
            if "delete" in cmd:
                self.secrets.discard(name)
                return ""
            return f"secret/{name}\n" if name in self.secrets else ""
        if "get" in cmd:  # namespaces, persistent volumes
            return '{"items": []}'
        return ""


def installer(
    monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster, home: Path, lab_credentials: Credentials | None = None
) -> infra.Installer:
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    monkeypatch.setattr(infra, "run", cluster.run)
    return infra.Installer(Kube(LabLocation(home=home, kube_context="lab-ctx")), lab_credentials or held())


def test_secrets_refuses_new_credentials_for_a_lab_whose_databases_have_theirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster, lab_credentials = FakeCluster("langfuse"), held()
    with pytest.raises(LabError, match="observability/langfuse") as raised:
        installer(monkeypatch, cluster, tmp_path, lab_credentials).install_secrets()
    assert "credentials import FILE" in str(raised.value) and "--force" in str(raised.value)
    assert lab_credentials.all() == {} and not cluster.applied


def test_a_secret_is_read_decoded_and_patched_with_only_the_change(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []
    answer: dict[str, object] = {"data": {"A": base64.b64encode(b"1").decode()}}

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        calls.append((cmd, stdin))
        return "lab-ctx\n" if "get-contexts" in cmd else json.dumps(answer) if "get" in cmd else ""

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    assert KUBE.secret_data("kube-system", "creds") == {"A": "1"}
    read_cmd = calls[-1][0]
    assert read_cmd[-8:] == ("-n", "kube-system", "get", "secret", "creds", "--ignore-not-found", "-o", "json")
    answer["data"] = None  # what the API answers for a Secret with no keys
    assert KUBE.secret_data("kube-system", "creds") == {}
    KUBE.patch_secret("kube-system", "creds", {"B": "2", "A": None})
    patch_cmd, patch = calls[-1]
    assert patch_cmd[-9:] == (
        "-n",
        "kube-system",
        "patch",
        "secret",
        "creds",
        "--type",
        "merge",
        "--patch-file",
        "/dev/stdin",
    )
    # the value travels on stdin only
    assert json.loads(patch or "") == {"data": {"B": "Mg==", "A": None}}


def test_a_missing_secret_is_created_rather_than_patched(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        calls.append((cmd, stdin))
        return "lab-ctx\n" if "get-contexts" in cmd else ""  # --ignore-not-found: no such Secret

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    assert KUBE.secret_data("kube-system", "creds") is None
    KUBE.patch_secret("kube-system", "creds", {"B": "2", "A": None})
    applied_cmd, applied = calls[-1]
    assert "apply" in applied_cmd and "patch" not in applied_cmd
    item = json.loads(applied or "")["items"][0]
    assert item["metadata"] == {"name": "creds", "namespace": "kube-system"} and item["data"] == {"B": "Mg=="}


def test_secrets_adds_the_ui_password_to_a_lab_made_before_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lab_credentials = held()
    lab_credentials.fill_missing({name: make for name, make in GENERATORS.items() if name != "LITELLM_UI_PASSWORD"})
    cluster = FakeCluster("litellm-db", "langfuse")
    installer(monkeypatch, cluster, tmp_path, lab_credentials).install_secrets()
    assert lab_credentials.missing(GENERATORS) == [] and cluster.applied


def test_the_gateway_step_asks_for_setup_secrets_on_a_lab_without_the_ui_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()  # credentials imported, say, but no Secret applied from them
    with pytest.raises(
        LabError, match=r"gateway/litellm-ui, the LiteLLM UI's login, is missing; run `llm-bonsai apply`"
    ):
        installer(monkeypatch, cluster, tmp_path, held(LITELLM_UI_PASSWORD="pw")).install_litellm(LabConfig())
    assert not cluster.applied


def test_secrets_force_writes_new_values_anyway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster, lab_credentials = FakeCluster("litellm-db", "langfuse"), held()
    installer(monkeypatch, cluster, tmp_path, lab_credentials).install_secrets(force=True)
    assert lab_credentials.missing(GENERATORS) == [] and cluster.applied


def test_secrets_reapplies_complete_credentials_without_asking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lab_credentials = held()
    lab_credentials.fill_missing(GENERATORS)
    cluster = FakeCluster("litellm-db", "langfuse")
    installer(monkeypatch, cluster, tmp_path, lab_credentials).install_secrets()
    assert cluster.applied


def test_teardown_deletes_the_database_secrets_with_their_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster("litellm-db", "langfuse")
    installer(monkeypatch, cluster, tmp_path).uninstall()
    assert cluster.secrets == set()


def test_a_partial_teardown_keeps_the_database_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster("litellm-db", "langfuse", failing=("langfuse",))
    installer(monkeypatch, cluster, tmp_path).uninstall()
    assert cluster.secrets == {"litellm-db", "langfuse"}


def test_ollama_pulls_each_declared_model_once_within_the_configured_memory() -> None:
    config = LabConfig(
        models=(
            ModelGroup(name="chat", ollama="qwen2.5:7b", kind="chat"),
            ModelGroup(name="chat-cheap", ollama="qwen2.5:7b", kind="chat", price=Price(input=0.00001)),
            ModelGroup(name="embed", ollama="nomic-embed-text", kind="embed"),
        ),
        ollama=Ollama(memory_limit="6Gi"),
    )
    values = infra.ollama_values(config, "none")
    assert values["ollama"] == {"models": {"pull": ["qwen2.5:7b", "nomic-embed-text"]}}
    assert values["resources"] == {"limits": {"memory": "6Gi"}}
    # Unset, the [ollama] settings leave Ollama's defaults: only the fixed environment.
    assert values["extraEnv"] == [
        {"name": "OLLAMA_NUM_PARALLEL", "value": "2"},
        {"name": "OLLAMA_KEEP_ALIVE", "value": "24h"},
    ]


def test_ollamas_settings_become_its_environment_and_a_quantized_cache_turns_on_flash_attention() -> None:
    tuned = Ollama(max_loaded_models=1, context_length=8192, kv_cache_type="q8_0")
    assert infra.ollama_env(tuned) == {
        "OLLAMA_NUM_PARALLEL": "2",
        "OLLAMA_KEEP_ALIVE": "24h",
        "OLLAMA_MAX_LOADED_MODELS": "1",
        "OLLAMA_CONTEXT_LENGTH": "8192",
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "OLLAMA_FLASH_ATTENTION": "1",
    }
    assert "OLLAMA_FLASH_ATTENTION" not in infra.ollama_env(Ollama(kv_cache_type="f16"))


def test_the_gateway_gets_every_model_group_plus_chat_broken_falling_back_to_the_default() -> None:
    proxy = infra.litellm_values(LabConfig())["gateway"]["config"]["proxy_config"]
    by_name = {entry["model_name"]: entry for entry in proxy["model_list"]}
    assert list(by_name) == ["chat-small", "embed", "chat-broken"]
    assert by_name["chat-small"]["litellm_params"] == {
        "model": "ollama_chat/qwen2.5:1.5b",
        "api_base": "http://ollama.models.svc.cluster.local:11434",
    }
    assert by_name["chat-small"]["model_info"] == {"input_cost_per_token": 0.0001, "output_cost_per_token": 0.0002}
    assert by_name["embed"]["litellm_params"]["model"] == "ollama/nomic-embed-text"
    assert by_name["embed"]["model_info"] == {"mode": "embedding"}
    assert by_name["chat-broken"]["litellm_params"]["model"] == "ollama_chat/qwen2.5:1.5b"
    assert by_name["chat-broken"]["litellm_params"]["num_retries"] == 0
    assert proxy["router_settings"] == {"fallbacks": [{"chat-broken": ["chat-small"]}]}


PROVIDER_CONFIG = LabConfig(
    models=(
        ModelGroup(name="cloud", provider="zai", model="glm-5.3-flash", key="ZAI_API_KEY", kind="chat"),
        ModelGroup(name="chat", ollama="llama3.2:1b", kind="chat"),
        ModelGroup(name="vectors", ollama="all-minilm", kind="embed"),
    )
)


def test_a_providers_group_reads_its_key_from_the_gateways_environment_and_ollama_skips_it() -> None:
    proxy = infra.litellm_values(PROVIDER_CONFIG)["gateway"]["config"]["proxy_config"]
    by_name = {entry["model_name"]: entry for entry in proxy["model_list"]}
    assert by_name["cloud"] == {
        "model_name": "cloud",
        "litellm_params": {"model": "zai/glm-5.3-flash", "api_key": "os.environ/ZAI_API_KEY"},
    }
    assert proxy["router_settings"] == {"fallbacks": [{"chat-broken": ["chat"]}]}  # the default stays local
    assert infra.ollama_values(PROVIDER_CONFIG, "none")["ollama"]["models"]["pull"] == ["llama3.2:1b", "all-minilm"]


def test_the_gateway_gets_only_the_provider_keys_its_model_groups_name() -> None:
    lab = held(ZAI_API_KEY="zk", OPENAI_API_KEY="ok")
    found = generated.provider_keys(lab, PROVIDER_CONFIG)
    assert found["metadata"] == {"name": "litellm-providers", "namespace": "gateway"}
    assert {k: base64.b64decode(v).decode() for k, v in found["data"].items()} == {"ZAI_API_KEY": "zk"}
    assert generated.provider_keys(lab, LabConfig())["data"] == {}  # local only: an empty Secret
    with pytest.raises(LabError, match=r"ZAI_API_KEY missing .* run `llm-bonsai credentials set ZAI_API_KEY`"):
        generated.provider_keys(held(), PROVIDER_CONFIG)


def test_a_changed_provider_key_rolls_the_gateway_and_counts_as_a_change_without_its_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    overlays: list[dict[str, Any]] = []
    recorded: list[dict[str, Any]] = []

    def helm_upgrade(self: Kube, chart: Chart, *args: object, overlay: dict[str, Any], **kwargs: object) -> None:
        overlays.append(overlay)

    def record(kube: Kube, step: str, inputs: dict[str, Any]) -> None:
        recorded.append(inputs)

    monkeypatch.setattr(Kube, "helm_upgrade", helm_upgrade)
    monkeypatch.setattr(applied, "record", record)

    def install(key: str) -> str:
        installer(monkeypatch, FakeCluster("litellm-ui"), tmp_path, held(ZAI_API_KEY=key)).install_litellm(
            PROVIDER_CONFIG
        )
        annotations = overlays[-1]["gateway"]["podAnnotations"]
        assert overlays[-1]["gateway"]["config"] == infra.litellm_values(PROVIDER_CONFIG)["gateway"]["config"]
        return str(annotations[infra.PROVIDER_KEYS_CHECKSUM])

    first, same, changed = install("zk-1"), install("zk-1"), install("zk-2")
    assert first == same != changed  # Helm rolls the pod only when a key's value changed
    assert recorded[0] == recorded[1] != recorded[2]  # so a key set with `credentials set` makes `apply` restart it
    assert "zk-1" not in str(overlays + recorded) and "zk-2" not in str(overlays + recorded)


def test_the_gateway_follows_a_config_without_prices_and_with_embeddings_first() -> None:
    config = LabConfig(
        models=(
            ModelGroup(name="vectors", ollama="all-minilm", kind="embed"),
            ModelGroup(name="chat", ollama="llama3.2:1b", kind="chat"),
        )
    )
    proxy = infra.litellm_values(config)["gateway"]["config"]["proxy_config"]
    assert [entry["model_name"] for entry in proxy["model_list"]] == ["vectors", "chat", "chat-broken"]
    assert [entry.get("model_info") for entry in proxy["model_list"]] == [{"mode": "embedding"}, None, None]
    assert proxy["model_list"][2]["litellm_params"]["model"] == "ollama_chat/llama3.2:1b"
    assert proxy["router_settings"] == {"fallbacks": [{"chat-broken": ["chat"]}]}


def test_teardown_removes_the_ingresses_it_finds_by_their_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    installer(monkeypatch, cluster, tmp_path).uninstall()
    deletes = [call for call in cluster.calls if "delete" in call and ingress.SELECTOR in call]
    assert len(deletes) == 1 and deletes[0][deletes[0].index("delete") + 1].startswith("ingress,secret")


def test_local_exposure_only_removes_the_ingresses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    installer(monkeypatch, cluster, tmp_path).install_ingress(Access())
    assert not any(call[0] in ("helm", "docker") for call in cluster.calls)
    assert any("delete" in call and ingress.SELECTOR in call for call in cluster.calls)


def test_setup_cluster_records_what_docker_shows_and_warns_about_the_rest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def docker(*cmd: str, **kwargs: object) -> str:
        if "inspect" in cmd:  # the memory cap, or the device requests of a cluster created without the GPU
            return f"{14 * infra.GIB}\n" if "{{.HostConfig.Memory}}" in cmd else "\n"
        raise LabError("`docker port lab 30443/tcp` exited with 1: Error: No public port '30443/tcp' published")

    cluster = FakeCluster()
    found = installer(monkeypatch, cluster, tmp_path).record_host
    monkeypatch.setattr(infra, "run", docker)  # after `installer`, which points infra.run at the fake cluster
    recorded = found(HostSettings(publish=LAN))
    assert recorded == HostSettings()  # an older cluster, created without published ports
    assert cluster.applied and "but the cluster publishes nothing" in capsys.readouterr().err


def test_setup_cluster_warns_when_the_cluster_still_publishes_what_host_toml_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def docker(*cmd: str, **kwargs: object) -> str:  # a cluster created with [publish], since removed
        if "inspect" in cmd:  # the memory cap, or the device requests of a cluster created without the GPU
            return f"{14 * infra.GIB}\n" if "{{.HostConfig.Memory}}" in cmd else "\n"
        return "0.0.0.0:8443\n" if f"{ingress.NODE_PORT}/tcp" in cmd else "0.0.0.0:16443\n"

    cluster = FakeCluster()
    found = installer(monkeypatch, cluster, tmp_path).record_host
    monkeypatch.setattr(infra, "run", docker)
    assert found(HostSettings()) == HostSettings()  # no domain to reach them on: recorded as local
    assert "host.toml has no [publish], but the cluster still publishes 8443 and 16443" in capsys.readouterr().err


def test_what_runs_is_read_from_docker_and_compared_with_host_toml() -> None:
    wanted = HostSettings(cluster=Cluster(memory_gib=12), publish=LAN)
    exact = infra.observed(wanted, 12, "none", {8443}, {16443})
    assert exact == wanted and infra.differences(wanted, exact) == []
    # An existing cluster keeps what it was created with: Docker's memory cap and published ports win.
    older = infra.observed(wanted, 14, "none", {9443}, {16443})
    assert older == HostSettings(cluster=Cluster(memory_gib=14), publish=Publish(domain="bonsai.lan", https=9443))
    assert infra.differences(wanted, older) == [
        "asks for 12 GiB of memory, but the cluster has 14",
        "publishes HTTPS on 8443 and the Kubernetes API on 16443, but the cluster publishes HTTPS on 9443 and "
        "the Kubernetes API on 16443",
    ]
    assert infra.observed(HostSettings(), None, "none", set(), set()) == HostSettings()  # no cap: as host.toml asks
    # Ports published by a cluster that host.toml no longer names a domain for: nothing to reach them on.
    assert infra.observed(HostSettings(), None, "none", {8443}, {16443}).publish is None
    # The GPU, too, comes with the cluster: one created without it doesn't gain it.
    gpu = HostSettings(cluster=Cluster(gpus="nvidia"))
    assert infra.observed(gpu, None, "none", set(), set()) == HostSettings()
    assert infra.differences(gpu, HostSettings()) == ['asks for gpus = "nvidia", but the cluster has "none"']


def test_the_cluster_is_sized_and_published_as_host_toml_says() -> None:
    assert not any(arg.startswith("--ports") for arg in infra.cluster_args("lab", HostSettings()))
    host = HostSettings(
        cluster=Cluster(cpus=8, memory_gib=12), publish=Publish(domain="bonsai.lan", https=9443, kubernetes=17443)
    )
    args = infra.cluster_args("lab", host)
    assert "--cpus=8" in args and "--memory=12g" in args and "--disk-size=40g" in args
    assert "--cni=kindnet" in args  # what enforces infra/network-policies.yaml
    published = [arg for arg in args if arg.startswith("--ports")]
    assert published == [f"--ports=9443:{ingress.NODE_PORT}", f"--ports=17443:{infra.APISERVER_PORT}"]
    assert not any(arg.startswith(("--gpus", "--container-runtime")) for arg in args)  # minikube's default runtime


def test_a_cluster_with_the_gpu_runs_on_dockers_runtime_and_ollama_asks_for_it() -> None:
    args = infra.cluster_args("lab", HostSettings(cluster=Cluster(gpus="nvidia")))
    assert args[-2:] == ["--gpus=nvidia", "--container-runtime=docker"]  # minikube passes GPUs on Docker's only
    gpu = infra.ollama_values(LabConfig(), "nvidia")["ollama"]["gpu"]
    assert gpu == {"enabled": True, "type": "nvidia", "number": 1}
    assert "gpu" not in infra.ollama_values(LabConfig(), "none")["ollama"]


def test_an_existing_cluster_is_started_as_it_was_created_without_the_gpus_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[tuple[str, ...]] = []

    def run(*cmd: str, **kwargs: object) -> str:
        if cmd[:3] == ("docker", "container", "inspect"):
            if cmd[-1] == "new":
                raise LabError("Error: No such container: new")
            return "abc123\n"
        started.append(cmd)
        return ""

    monkeypatch.setattr(infra, "run", run)
    gpu = HostSettings(cluster=Cluster(gpus="nvidia"))
    infra.create_cluster("new", gpu)
    infra.create_cluster("old", gpu)  # created on containerd: --container-runtime=docker would change it
    new_start, _, old_start, _ = started
    assert "--gpus=nvidia" in new_start and "--container-runtime=docker" in new_start
    assert not any(arg.startswith(("--gpus", "--container-runtime")) for arg in old_start)


def test_ollama_isnt_installed_for_a_gpu_no_node_advertises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lab = installer(monkeypatch, FakeCluster(), tmp_path)
    node = {"metadata": {"name": "lab"}, "status": {"allocatable": {"cpu": "6", "nvidia.com/gpu": "0"}}}

    def nodes(self: Kube, *args: str, **kwargs: object) -> dict[str, object]:  # kubectl get nodes -o json
        return {"items": [node]}

    monkeypatch.setattr(Kube, "kubectl_json", nodes)
    with pytest.raises(LabError, match=r"no node advertises nvidia\.com/gpu"):
        lab.install_ollama(LabConfig(), "nvidia")


def test_the_gpu_is_read_from_the_clusters_device_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    def docker(*cmd: str, **kwargs: object) -> str:  # docker inspect -f <template> <profile>
        return {"lab": "gpu \n", "cpu": "\n"}[cmd[-1]]

    monkeypatch.setattr(infra, "run", docker)
    assert infra.gpus_of("lab") == "nvidia" and infra.gpus_of("cpu") == "none"


def test_only_bindings_on_every_interface_count_as_published() -> None:
    assert ingress.published_ports("0.0.0.0:8443\n[::]:8443\n") == {8443}
    assert ingress.published_ports("127.0.0.1:49946\n") == set()  # minikube's own, for this machine only
    assert ingress.published_ports("") == set()


def test_every_page_gets_an_ingress_on_its_host_and_only_prometheus_gets_basic_auth() -> None:
    objects = ingress.ingress_objects(NETWORK, "pw")
    ingresses = {o["metadata"]["name"]: o for o in objects if o["kind"] == "Ingress"}
    assert {name: o["spec"]["rules"][0]["host"] for name, o in ingresses.items()} == {
        "langfuse": "langfuse.bonsai.lan",
        "gateway": "gateway.bonsai.lan",
        "gateway-not-found": "gateway.bonsai.lan",
        "prometheus": "prometheus.bonsai.lan",
    }
    assert ingresses["gateway"]["metadata"]["namespace"] == "gateway"
    middlewares = {
        name: o["metadata"]["annotations"].get("traefik.ingress.kubernetes.io/router.middlewares")
        for name, o in ingresses.items()
    }
    assert middlewares == {
        "langfuse": None,
        "gateway": None,
        "gateway-not-found": "gateway-not-found@kubernetescrd",
        "prometheus": "observability-prometheus-basic-auth@kubernetescrd",
    }
    # Everything it makes in the platform's namespaces carries the labels teardown deletes it by.
    assert all(o["metadata"]["labels"] == ingress.LABELS for o in objects)
    (auth,) = (o for o in objects if o["kind"] == "Secret")
    assert auth["type"] == "kubernetes.io/basic-auth"


def test_the_ingress_hides_the_gateways_api_map_ahead_of_its_catch_all() -> None:
    objects = ingress.ingress_objects(NETWORK, "pw")
    hidden = next(o for o in objects if o["metadata"]["name"] == "gateway-not-found" and o["kind"] == "Ingress")
    paths = hidden["spec"]["rules"][0]["http"]["paths"]
    assert [(p["path"], p["pathType"]) for p in paths] == [("/routes", "Exact"), ("/openapi.json", "Exact")]
    assert int(hidden["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.priority"]) > len(
        "Host(`gateway.bonsai.lan`) && PathPrefix(`/`)"
    )
    (refusal,) = (o for o in objects if o["kind"] == "Middleware" and o["metadata"]["name"] == "not-found")
    assert refusal["metadata"]["namespace"] == "gateway"
    assert refusal["spec"]["ipAllowList"]["rejectStatusCode"] == 404


def test_the_lab_certificate_names_every_page_host_and_its_ca_only_the_domain() -> None:
    certificate = ingress.pages_certificate(NETWORK)
    assert certificate["spec"]["dnsNames"] == ["langfuse.bonsai.lan", "gateway.bonsai.lan", "prometheus.bonsai.lan"]
    assert certificate["spec"]["issuerRef"]["name"] == ingress.CA_ISSUER
    (ca,) = (o for o in ingress.ca_objects(NETWORK) if o["kind"] == "Certificate")
    assert ca["spec"]["nameConstraints"] == {"critical": True, "permitted": {"dnsDomains": ["bonsai.lan"]}}


def test_a_ca_made_for_another_domain_is_issued_again() -> None:
    (ca,) = (o for o in ingress.ca_objects(NETWORK) if o["kind"] == "Certificate")
    assert not ingress.ca_for_another_domain(ca, NETWORK)
    assert ingress.ca_for_another_domain(ca, Access(publish=Publish(domain="other.lan")))
    assert ingress.ca_for_another_domain({"spec": {"isCA": True}}, NETWORK)  # made before name constraints


def test_only_an_unpublished_port_reads_as_nothing_published(monkeypatch: pytest.MonkeyPatch) -> None:
    def docker_down(*cmd: str, **kwargs: object) -> str:
        raise LabError("`docker port lab 30443/tcp` exited with 1: Cannot connect to the Docker daemon")

    monkeypatch.setattr(infra, "run", docker_down)
    with pytest.raises(LabError, match="Docker daemon"):
        infra.published_on("lab", ingress.NODE_PORT)

    def unpublished(*cmd: str, **kwargs: object) -> str:
        raise LabError("`docker port …` exited with 1: Error: No public port '30443/tcp' published for lab")

    monkeypatch.setattr(infra, "run", unpublished)
    assert infra.published_on("lab", ingress.NODE_PORT) == set()


def remote_location(tmp_path: Path) -> LabLocation:
    (tmp_path / "kubeconfig").write_text("{}")
    return LabLocation(home=tmp_path, kube_context="lab-ctx")


def test_a_lab_home_with_a_kubeconfig_drives_the_lab_through_it(tmp_path: Path) -> None:
    kube = Kube(remote_location(tmp_path))
    assert kube.kubectl_argv()[:3] == ["kubectl", "--kubeconfig", str(tmp_path / "kubeconfig")]
    assert KUBE.kubectl_argv()[:2] == ["kubectl", "--context"]


def test_helm_uses_the_lab_homes_kubeconfig_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, ...]] = []

    def record(*cmd: str, **kwargs: object) -> str:
        calls.append(cmd)
        return "lab-ctx\n"

    monkeypatch.setattr("llm_bonsai.clients.kube.run", record)
    Kube(remote_location(tmp_path)).helm("list")
    assert all(call[1:3] == ("--kubeconfig", str(tmp_path / "kubeconfig")) for call in calls)


def test_the_lab_host_is_named_with_how_it_is_reached_from_another_machine(tmp_path: Path) -> None:
    local = LabLocation(home=tmp_path / "local", kube_context="lab-ctx")
    assert remote.lab_host(local, "https://127.0.0.1:49946") == "this machine"
    away = remote.lab_host(remote_location(tmp_path), "https://bonsai.lan:16443")
    assert away.startswith("bonsai.lan, reached remotely through its Kubernetes API at https://bonsai.lan:16443")
    assert str(tmp_path / "kubeconfig") in away


def remote_kube(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Kube:
    """A Kube for a platform on another machine, whose kubeconfig points at https://bonsai.lan:16443."""

    def run(*cmd: str, **kwargs: object) -> str:
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "view" in cmd:
            return "https://bonsai.lan:16443"
        raise LabError("`kubectl get pods` exited with 1:\nUnable to connect to the server: dial tcp: i/o timeout")

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    return Kube(remote_location(tmp_path))


def test_from_another_machine_an_unreachable_api_names_the_lab_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kube = remote_kube(monkeypatch, tmp_path)
    assert kube.remote_host() == "bonsai.lan"
    with pytest.raises(LabError, match=r"the lab host bonsai.lan doesn't answer at https://bonsai.lan:16443: is it on"):
        kube.kubectl("get", "pods")
    assert kube.lab_host_unreachable("Error from server (NotFound): pods not found") is None
    on_host = Kube(LabLocation(home=tmp_path / "local", kube_context="lab-ctx"))
    assert on_host.remote_host() is None
    assert on_host.lab_host_unreachable("Unable to connect to the server: dial tcp: i/o timeout") is None


def test_minikube_commands_refuse_to_run_away_from_the_lab_host(tmp_path: Path) -> None:
    with pytest.raises(LabError, match="host up runs on the lab host"):
        remote_location(tmp_path).require_lab_host("host up")
    LabLocation(home=tmp_path / "local", kube_context="lab-ctx").require_lab_host("host up")


def test_away_from_the_lab_host_leftover_data_directories_are_reported_not_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    volume = {
        "metadata": {"name": "pv-1"},
        "spec": {"claimRef": {"namespace": "gateway"}, "hostPath": {"path": f"{infra.HOSTPATH_ROOT}gateway/data"}},
    }
    calls: list[tuple[str, ...]] = []

    def run(*cmd: str, **kwargs: object) -> str:
        calls.append(cmd)
        return "lab-ctx\n" if "get-contexts" in cmd else json.dumps({"items": [volume]})

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    monkeypatch.setattr(infra, "run", run)
    said = infra.Installer(Kube(remote_location(tmp_path)), held()).delete_orphaned_volumes()
    assert "stay on the node" in said and not any(call[0] == "minikube" for call in calls)


def test_an_overridden_gateway_upgrade_forgets_its_record_before_it_can_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    forgotten: list[str | None] = []

    def forget(kube: Kube, step: str | None = None) -> None:
        forgotten.append(step)

    monkeypatch.setattr(applied, "forget", forget)
    cluster = FakeCluster(generated.UI_SECRET, failing=("litellm",))  # helm's --wait times out, say
    with pytest.raises(LabError):
        installer(monkeypatch, cluster, tmp_path).install_litellm(LabConfig(), ["gateway.replicaCount=2"])
    assert forgotten == ["litellm"]  # so `apply` puts back the lab config's gateway


def test_a_command_for_a_person_is_pinned_like_the_clis_own(tmp_path: Path) -> None:
    assert KUBE.command_line("get", "pods", namespace="gateway") == "kubectl --context lab-ctx -n gateway get pods"
    (tmp_path / "kubeconfig").write_text("{}")  # a workstation's lab home
    workstation = Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))
    assert workstation.command_line("top", "pods", "-A") == (
        f"kubectl --kubeconfig {tmp_path / 'kubeconfig'} --context lab-ctx top pods -A"
    )
