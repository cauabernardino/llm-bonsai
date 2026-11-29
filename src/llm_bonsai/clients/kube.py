"""kubectl and helm, pinned to the lab's context."""

import json
import time
from collections.abc import Iterable, Mapping
from typing import Any

from llm_bonsai import report
from llm_bonsai.clients.shell import run
from llm_bonsai.config.location import LabLocation, infra_file
from llm_bonsai.core.errors import LabError
from llm_bonsai.models.lab import Chart


def missing_context(context: str) -> str:
    return (
        f"no kube context {context!r}: create the lab's cluster with `llm-bonsai setup cluster`. "
        "A lab created by an earlier llm-bonsai runs in the `minikube` context instead: "
        "`export LLM_BONSAI_CONTEXT=minikube`."
    )


class Kube:
    def __init__(self, location: LabLocation) -> None:
        self.location = location
        self._context_found = False

    def require_context(self) -> None:
        """Fail with a pointer to `setup cluster` instead of kubectl's own error when the lab's context is missing."""
        if self._context_found:
            return
        if self.location.kube_context not in run("kubectl", "config", "get-contexts", "-o", "name").split():
            raise LabError(missing_context(self.location.kube_context))
        self._context_found = True

    def kubectl_argv(self, namespace: str | None = None) -> list[str]:
        scope = ["-n", namespace] if namespace else []
        return ["kubectl", "--context", self.location.kube_context, *scope]

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        self.require_context()
        return run(*self.kubectl_argv(namespace), *args, stdin=stdin)

    def kubectl_json(self, *args: str, namespace: str | None = None) -> Any:
        return json.loads(self.kubectl(*args, "-o", "json", namespace=namespace))

    def apply_file(self, relative: str) -> None:
        """`kubectl apply` a manifest under infra/."""
        report.console.print(
            self.kubectl("apply", "-f", str(infra_file(relative))), end="", style="dim", soft_wrap=True
        )

    def apply_objects(self, objects: Iterable[dict[str, Any]]) -> None:
        """`kubectl apply` objects built in Python, so re-runs update instead of failing."""
        manifest = {"apiVersion": "v1", "kind": "List", "items": list(objects)}
        report.console.print(
            self.kubectl("apply", "-f", "-", stdin=json.dumps(manifest)), end="", style="dim", soft_wrap=True
        )

    def rollout_status(self, workload: str, namespace: str, timeout_s: int) -> None:
        self.kubectl("rollout", "status", workload, f"--timeout={timeout_s}s", namespace=namespace)

    def wait_ready(self, namespace: str, timeout_s: int = 600, quiet: bool = False) -> None:
        """Block until every Deployment and StatefulSet in `namespace` has rolled out, under one deadline."""
        workloads = self.kubectl("get", "deployments,statefulsets", "-o", "name", namespace=namespace).split()
        if not workloads:
            raise LabError(f"no deployments or statefulsets in namespace {namespace!r}")
        deadline = time.monotonic() + timeout_s
        for workload in workloads:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise LabError(f"timed out before {namespace}/{workload} was ready")
            if not quiet:
                report.note(f"waiting for {namespace}/{workload} (up to {remaining}s)…")
            self.rollout_status(workload, namespace, remaining)
        if not quiet:
            report.line(("✓ ", "green"), f"all {len(workloads)} workloads in {namespace} are ready")

    def wait_for_crds(self, *crds: str) -> None:
        self.kubectl("wait", "--for=condition=Established", "--timeout=120s", *(f"crd/{crd}" for crd in crds))

    def helm(self, *args: str, capture: bool = True, stdin: str | None = None) -> str:
        self.require_context()
        return run("helm", "--kube-context", self.location.kube_context, *args, capture=capture, stdin=stdin)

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
        quiet: bool = False,
    ) -> None:
        """Install or upgrade `chart`. `overlay` holds the values generated from the lab config; JSON is YAML."""
        args = self.upgrade_args(chart, set_values, values_on_stdin=overlay is not None)
        self.helm(*args, capture=quiet, stdin=json.dumps(overlay) if overlay is not None else None)
