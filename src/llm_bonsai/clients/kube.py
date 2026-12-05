"""kubectl and helm, pinned to the platform's context."""

import base64
import json
import shlex
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from llm_bonsai.clients.credentials import encoded, secret
from llm_bonsai.clients.shell import run
from llm_bonsai.config.location import LabLocation, infra_file
from llm_bonsai.errors import LabError
from llm_bonsai.models.lab import Chart, Service


def missing_context(context: str, kubeconfig: Path | None) -> str:
    if kubeconfig is not None:
        return (
            f"no kube context {context!r} in {kubeconfig}; "
            "join the platform again with `llm-bonsai join you@<lab host>`"
        )
    return (
        f"no kube context {context!r}: create the platform's cluster with `llm-bonsai host up`. "
        "A platform created by an earlier llm-bonsai runs in the `minikube` context instead: "
        "`export LLM_BONSAI_CONTEXT=minikube`."
    )


def revoked(detail: str) -> LabError | None:
    """A clear error when this workstation's certificate still says who it is, but grants nothing any more."""
    if f'is forbidden: User "{WORKSTATION_USER_PREFIX}' not in detail:
        return None
    return LabError(
        "this workstation's certificate no longer grants access to the platform: it was revoked with "
        "`llm-bonsai workstations remove`. `llm-bonsai join you@<lab host>` restores it."
    )


# The user every workstation's certificate names, before its name (core/workstations.py).
WORKSTATION_USER_PREFIX = "llm-bonsai:workstation:"
# How kubectl and helm say they couldn't reach the API server at all.
UNREACHABLE = ("Unable to connect to the server", "The connection to the server", "Kubernetes cluster unreachable")


class Kube:
    def __init__(self, location: LabLocation) -> None:
        self.location = location
        self._context_found = False

    def require_context(self) -> None:
        """Fail with a pointer to `host up`, not kubectl's own error, when the platform's context is missing."""
        if self._context_found:
            return
        contexts = run(*self._kubeconfig_argv("kubectl"), "config", "get-contexts", "-o", "name").split()
        if self.location.kube_context not in contexts:
            raise LabError(missing_context(self.location.kube_context, self.location.kubeconfig))
        self._context_found = True

    def _kubeconfig_argv(self, tool: str) -> list[str]:
        kubeconfig = self.location.kubeconfig
        return [tool, "--kubeconfig", str(kubeconfig)] if kubeconfig else [tool]

    def kubectl_argv(self, namespace: str | None = None) -> list[str]:
        scope = ["-n", namespace] if namespace else []
        return [*self._kubeconfig_argv("kubectl"), "--context", self.location.kube_context, *scope]

    def command_line(self, *args: str, namespace: str | None = None) -> str:
        """A kubectl command for a person to run: pinned to the platform's cluster like the CLI's own calls."""
        return shlex.join([*self.kubectl_argv(namespace), *args])

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        self.require_context()
        try:
            return run(*self.kubectl_argv(namespace), *args, stdin=stdin)
        except LabError as error:
            raise self.lab_host_unreachable(str(error)) or revoked(str(error)) or error from error

    def kubectl_to_terminal(self, *args: str, namespace: str | None = None) -> None:
        """kubectl with its output straight on the terminal, for what's long or never ends (`logs --follow`)."""
        self.require_context()
        run(*self.kubectl_argv(namespace), *args, capture=False)

    def service_get(self, service: Service, path: str, timeout_s: int = 10) -> Any:
        """A GET to a Service's API through the API server's service proxy: JSON, and no port-forward to open."""
        proxied = f"/api/v1/namespaces/{service.namespace}/services/{service.name}:{service.port}/proxy{path}"
        answer = self.kubectl(f"--request-timeout={timeout_s}s", "get", "--raw", proxied)
        try:
            return json.loads(answer)
        except ValueError as error:
            raise LabError(
                f"{service.namespace}/{service.name} answered {path} with something other than JSON"
            ) from error

    def api_server(self) -> str:
        """The Kubernetes API the platform's context points at, read from the kubeconfig: no request is made."""
        self.require_context()
        return run(*self.kubectl_argv(), "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")

    def remote_host(self) -> str | None:
        """The lab host's name when the platform runs on another machine; None on the lab host."""
        if self.location.on_lab_host:
            return None
        server = self.api_server()
        return urlsplit(server).hostname or server

    def lab_host_unreachable(self, detail: str) -> LabError | None:
        """From another machine, a clear error when kubectl or helm couldn't reach the lab host at all."""
        if self.location.on_lab_host or not any(sign in detail for sign in UNREACHABLE):
            return None
        server = self.api_server()
        last = detail.strip().splitlines()[-1]
        return LabError(
            f"the lab host {urlsplit(server).hostname or server} doesn't answer at {server}: "
            f"is it on, awake and on this network? ({last})"
        )

    def configmap_data(self, namespace: str, name: str) -> dict[str, str] | None:
        """A ConfigMap's data, or None when there's no such ConfigMap."""
        found = self.kubectl("get", "configmap", name, "--ignore-not-found", "-o", "json", namespace=namespace)
        if not found:
            return None
        data: dict[str, object] = json.loads(found).get("data") or {}
        return {key: str(value) for key, value in data.items()}

    def secret_data(self, namespace: str, name: str) -> dict[str, str] | None:
        """A Secret's data, decoded, or None when there's no such Secret."""
        found = self.kubectl("get", "secret", name, "--ignore-not-found", "-o", "json", namespace=namespace)
        if not found:
            return None
        data: dict[str, str] = json.loads(found).get("data") or {}
        return {key: base64.b64decode(value).decode() for key, value in data.items()}

    def patch_secret(self, namespace: str, name: str, changes: Mapping[str, str | None]) -> None:
        """Set keys of a Secret, or remove them (None), creating it if needed. Only the change is sent, as a
        merge patch, so it can't undo what another machine wrote meanwhile; values travel on stdin."""
        if self.secret_data(namespace, name) is None:
            created = {key: value for key, value in changes.items() if value is not None}
            self.apply_objects([secret(name, namespace, created)])
            return
        data = {key: None if value is None else encoded({key: value})[key] for key, value in changes.items()}
        self._merge_patch("secret", name, namespace, data)

    def patch_configmap(self, namespace: str, name: str, changes: Mapping[str, str | None]) -> None:
        """Set keys of a ConfigMap, or remove them (None), creating it if needed. Only the change is sent, and a
        first write that finds another machine's just created merges into it rather than replacing it."""
        try:
            self._merge_patch("configmap", name, namespace, changes)
            return
        except LabError as error:
            if "NotFound" not in str(error):
                raise
        data = {key: value for key, value in changes.items() if value is not None}
        created = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace}}
        try:
            self.kubectl("create", "-f", "-", stdin=json.dumps({**created, "data": data}))
        except LabError as error:
            if "AlreadyExists" not in str(error):
                raise
            self._merge_patch("configmap", name, namespace, changes)

    def _merge_patch(self, kind: str, name: str, namespace: str, data: Mapping[str, str | None]) -> None:
        patch = json.dumps({"data": data})
        self.kubectl(
            "patch", kind, name, "--type", "merge", "--patch-file", "/dev/stdin", namespace=namespace, stdin=patch
        )

    def kubectl_json(self, *args: str, namespace: str | None = None) -> Any:
        return json.loads(self.kubectl(*args, "-o", "json", namespace=namespace))

    def apply_file(self, relative: str) -> str:
        """`kubectl apply` a manifest under infra/; what kubectl says it did."""
        return self.kubectl("apply", "-f", str(infra_file(relative)))

    def apply_objects(self, objects: Iterable[dict[str, Any]]) -> str:
        """`kubectl apply` objects built in Python, so re-runs update instead of failing; what kubectl says."""
        manifest = {"apiVersion": "v1", "kind": "List", "items": list(objects)}
        return self.kubectl("apply", "-f", "-", stdin=json.dumps(manifest))

    def rollout_status(self, workload: str, namespace: str, timeout_s: int) -> None:
        self.kubectl("rollout", "status", workload, f"--timeout={timeout_s}s", namespace=namespace)

    def wait_ready(
        self, namespace: str, timeout_s: int = 600, on_wait: Callable[[str, int], None] = lambda workload, s: None
    ) -> int:
        """Block until every Deployment and StatefulSet in `namespace` has rolled out, under one deadline;
        how many there are. `on_wait` hears of each workload, and the seconds left, before it waits."""
        workloads = self.kubectl("get", "deployments,statefulsets", "-o", "name", namespace=namespace).split()
        if not workloads:
            raise LabError(f"no deployments or statefulsets in namespace {namespace!r}")
        deadline = time.monotonic() + timeout_s
        for workload in workloads:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise LabError(f"timed out before {namespace}/{workload} was ready")
            on_wait(workload, remaining)
            self.rollout_status(workload, namespace, remaining)
        return len(workloads)

    def wait_for_crds(self, *crds: str) -> None:
        self.kubectl("wait", "--for=condition=Established", "--timeout=120s", *(f"crd/{crd}" for crd in crds))

    def helm(self, *args: str, capture: bool = True, stdin: str | None = None) -> str:
        self.require_context()
        argv = [*self._kubeconfig_argv("helm"), "--kube-context", self.location.kube_context, *args]
        try:
            return run(*argv, capture=capture, stdin=stdin)
        except LabError as error:
            raise self.lab_host_unreachable(str(error)) or revoked(str(error)) or error from error

    def upgrade_args(self, chart: Chart, set_values: Iterable[str] = (), values_on_stdin: bool = False) -> list[str]:
        """The `helm upgrade --install` arguments (after `helm --kube-context …`) for a chart.

        `values_on_stdin` reads one more values file from stdin, after the chart's own and before `--set`.
        """
        args = ["upgrade", "--install", chart.release, chart.chart, "--version", chart.version, "-n", chart.namespace]
        if chart.repo:
            args += ["--repo", chart.repo]
        if chart.values:
            args += ["-f", str(infra_file(chart.values))]
        if values_on_stdin:
            args += ["-f", "-"]
        if chart.create_namespace:
            args.append("--create-namespace")
        if chart.wait_timeout:
            args += ["--wait", "--timeout", chart.wait_timeout]
        for value in set_values:
            args += ["--set", value]
        return args

    def helm_upgrade(
        self,
        chart: Chart,
        set_values: Iterable[str] = (),
        overlay: Mapping[str, Any] | None = None,
        show_output: bool = True,
    ) -> None:
        """Install or upgrade `chart`, with helm's output on the terminal unless `show_output` is off.
        `overlay` holds the values generated from the lab config; JSON is YAML."""
        args = self.upgrade_args(chart, set_values, values_on_stdin=overlay is not None)
        self.helm(*args, capture=not show_output, stdin=json.dumps(overlay) if overlay is not None else None)
