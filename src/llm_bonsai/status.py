"""`llm-bonsai status`: the cluster and each piece of the lab, as Kubernetes sees them.

Read-only and kubectl only: no port-forwards, so it works while the gateway or Langfuse is down.
Whether they answer requests is `probe smoke`'s job.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.errors import LabError
from llm_bonsai.models import Component, Node, NodeMetrics, Pod, PodMetrics
from llm_bonsai.setup.infra import CLUSTER_CPUS, CLUSTER_MEMORY_GIB

QUANTITY = re.compile(r"([0-9.]+)([a-zA-Z]*)")
SUFFIXES = {
    "": 1.0,
    "n": 1e-9, "u": 1e-6, "m": 1e-3,
    "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
}  # fmt: skip
GIB = 2**30


def quantity(text: str) -> float:
    """A Kubernetes quantity as a plain number: 1536Mi → bytes, 250m → cores."""
    found = QUANTITY.fullmatch(text)
    if found is None or found[2] not in SUFFIXES:
        raise ValueError(f"not a Kubernetes quantity: {text!r}")
    return float(found[1]) * SUFFIXES[found[2]]


@dataclass(frozen=True)
class ComponentStatus:
    component: Component
    pods: tuple[Pod, ...]
    memory_used: float | None  # bytes; None without metrics for every pod

    @property
    def ready(self) -> int:
        return sum(pod.ready for pod in self.pods)

    @property
    def healthy(self) -> bool:
        return bool(self.pods) and self.ready == len(self.pods)

    @property
    def restarts(self) -> int:
        return sum(c.restart_count for pod in self.pods for c in pod.status.container_statuses)

    @property
    def oom_killed(self) -> bool:
        """Whether a container's last restart was the kernel killing it for going over its memory limit."""
        return any(
            c.last_state.terminated is not None and c.last_state.terminated.reason == "OOMKilled"
            for pod in self.pods
            for c in pod.status.container_statuses
        )

    @property
    def memory_limit(self) -> float | None:
        """The sum of its containers' limits; None if one has none."""
        limits = [c.resources.limits.get("memory") for pod in self.pods for c in pod.spec.containers]
        return sum(quantity(limit) for limit in limits if limit) if limits and all(limits) else None


def assess(pods: Sequence[Pod], metrics: Sequence[PodMetrics] | None) -> list[ComponentStatus]:
    """Each component's pods (finished Job pods and ones shutting down aside) and the memory they use now."""
    usage = {
        (m.metadata.namespace, m.metadata.name): sum(quantity(c.usage.get("memory", "0")) for c in m.containers)
        for m in metrics or ()
    }
    found: list[ComponentStatus] = []
    for component in COMPONENTS:
        mine = tuple(
            pod
            for pod in pods
            if pod.metadata.namespace == component.namespace
            and pod.matches(component.selector)
            and pod.status.phase != "Succeeded"
            and not pod.terminating
        )
        used = [usage.get((pod.metadata.namespace, pod.name)) for pod in mine]
        memory = sum(u for u in used if u is not None) if mine and None not in used else None
        found.append(ComponentStatus(component, mine, memory))
    return found


def unhealthy(statuses: Sequence[ComponentStatus]) -> list[ComponentStatus]:
    """The required components that aren't ready: missing ones too. An optional one only once installed."""
    return [s for s in statuses if not s.healthy and (s.component.required or s.pods)]


def gib(amount: float) -> str:
    return f"{amount / GIB:.1f}"


def memory_cells(status: ComponentStatus) -> tuple[str, str]:
    """Memory used against the limit, in the limit's unit (MiB below 1 GiB), and the share of it used."""
    used, limit = status.memory_used, status.memory_limit
    if limit is None:
        return ("–" if used is None else f"{gib(used)} GiB, no limit"), ""
    unit, size, digits = ("GiB", GIB, 1) if limit >= GIB else ("MiB", 2**20, 0)
    if used is None:
        return f"? / {limit / size:.{digits}f} {unit}", ""
    return f"{used / size:.{digits}f} / {limit / size:.{digits}f} {unit}", f"{used / limit:.0%}"


def memory_total(statuses: Sequence[ComponentStatus]) -> str:
    total = gib(sum(status.memory_used or 0 for status in statuses))
    unmeasured = [s.component.name for s in statuses if s.pods and s.memory_used is None]
    if not unmeasured:
        return f"The lab's pods use {total} GiB in all."
    # metrics-server samples about once a minute, so a new pod has no figure yet.
    missing = ", ".join(unmeasured)
    return f"The lab's pods use {total} GiB, not counting {missing}: metrics-server hasn't measured them yet."


def node_line(node: Node, metrics: NodeMetrics | None) -> list[str | tuple[str, str]]:
    state: tuple[str, str] = ("Ready", "green") if node.ready else ("not Ready", "bold red")
    if metrics is None:
        use = "no usage: metrics-server isn't answering"
    else:
        cpu, memory = quantity(metrics.usage["cpu"]), quantity(metrics.usage["memory"])
        use = f"in use: CPU {cpu:.1f} cores, memory {gib(memory)} GiB"
    return [("node ", "bold"), f"{node.metadata.name} ", state, f" · {use}"]


def capacity_note(node: Node) -> str | None:
    """With minikube's docker driver the node reports the Docker VM's CPUs and memory, not the smaller cap
    `setup cluster` gave its container, so Kubernetes' own percentages (`kubectl top`) overstate the room."""
    cpus, memory = quantity(node.status.allocatable["cpu"]), quantity(node.status.allocatable["memory"])
    if cpus <= CLUSTER_CPUS and memory <= CLUSTER_MEMORY_GIB * GIB:
        return None
    return (
        f"`setup cluster` caps the lab's minikube at {CLUSTER_CPUS} CPUs and {CLUSTER_MEMORY_GIB} GiB; "
        f"the node reports the Docker VM's {cpus:g} CPUs and {gib(memory)} GiB, "
        "so `kubectl top`'s percentages overstate the room."
    )


def metrics(kube: Kube, kind: str) -> list[object] | None:
    """metrics-server's current usage of every pod or node; None while it isn't answering."""
    try:
        items: list[object] = json.loads(kube.kubectl("get", "--raw", f"/apis/metrics.k8s.io/v1beta1/{kind}"))["items"]
    except LabError:
        return None
    return items


def run(kube: Kube) -> bool:
    """Print the status; whether every node and required component is ready."""
    try:
        nodes = [Node.model_validate(n) for n in kube.kubectl_json("--request-timeout=10s", "get", "nodes")["items"]]
    except LabError as error:
        raise LabError(
            f"the cluster behind kube context {kube.location.kube_context!r} doesn't answer; is it running? "
            f"`minikube start -p {kube.location.minikube_profile}` starts it ({str(error).splitlines()[-1]})"
        ) from error
    pods = [Pod.model_validate(p) for p in kube.kubectl_json("get", "pods", "--all-namespaces")["items"]]
    pod_metrics = metrics(kube, "pods")
    node_metrics = metrics(kube, "nodes")
    usage = {m.metadata.name: m for m in (NodeMetrics.model_validate(n) for n in node_metrics or ())}

    report.line(("context ", "bold"), kube.location.kube_context)
    for node in nodes:
        report.line(*node_line(node, usage.get(node.metadata.name)))
        note = capacity_note(node)
        if note:
            report.note(note)
    statuses = assess(pods, None if pod_metrics is None else [PodMetrics.model_validate(m) for m in pod_metrics])
    table = report.table(
        report.fixed("component"),
        report.right("ready"),
        report.right("restarts"),
        report.right("memory"),
        report.right("used"),
    )
    namespace = None
    for status in statuses:
        component = status.component
        if component.namespace != namespace:
            namespace = component.namespace
            table.add_row(Text(namespace, style="bold"), "", "", "", "")
        name = f"  {component.name}"
        if not status.pods:
            missing = (
                Text("no pods", style="bold red") if component.required else Text("no pods (optional)", style="dim")
            )
            table.add_row(name, "–", "–", missing, "")
            continue
        ready = Text(f"{status.ready}/{len(status.pods)}", style="" if status.healthy else "bold red")
        restarts = Text(str(status.restarts))
        if status.oom_killed:
            restarts.append(" OOMKilled", style="bold yellow")
        table.add_row(name, ready, restarts, *memory_cells(status))
    report.show(table)
    if pod_metrics is None:
        report.note("No memory use: metrics-server isn't answering (`kubectl top pods` says why).")
    else:
        report.note(memory_total(statuses))
    failing = unhealthy(statuses)
    down = [node.metadata.name for node in nodes if not node.ready]
    if not failing and not down:
        report.line(("✓ ", "bold green"), "the node and every installed component are ready")
        return True
    problems = [f"node {name}" for name in down] + [
        f"{s.component.name} ({s.ready}/{len(s.pods)} ready)"
        if s.pods
        else f"{s.component.name} (no pods; `setup {s.component.setup}` installs it)"
        for s in failing
    ]
    report.line(("✗ not ready: ", "bold red"), ", ".join(problems))
    return False
