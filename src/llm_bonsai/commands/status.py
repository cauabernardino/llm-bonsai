"""`llm-bonsai status`: the cluster and each piece of the lab, as Kubernetes sees them.

Read-only and kubectl only: no port-forwards, so it works while the gateway or Langfuse is down.
Whether they answer requests is `probe smoke`'s job. A rollout counts as not ready while its new
pod starts, so `status` right after a `setup` step can fail for a minute.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.commands.setup.infra import CLUSTER_CPUS, CLUSTER_MEMORY_GIB
from llm_bonsai.config.location import DEFAULT_CONTEXT
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Node, NodeMetrics, Pod, PodMetrics
from llm_bonsai.models.lab import Component

QUANTITY = re.compile(r"\+?(\d+\.?\d*|\.\d+)(?:([eE][+-]?\d+)|([a-zA-Z]*))")
SUFFIXES = {
    "": 1.0,
    "n": 1e-9, "u": 1e-6, "m": 1e-3,
    "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
}  # fmt: skip
GIB = 2**30
NEAR_LIMIT = 0.9  # memory use worth a second look


def quantity(text: str | None) -> float | None:
    """A Kubernetes quantity as a plain number (1536Mi → bytes, 250m → cores, 1e9 → 1e9); None if absent
    or in a form this doesn't know, so one odd value shows as "?" instead of failing the command."""
    found = QUANTITY.fullmatch(text or "")
    if found is None:
        return None
    number, exponent, suffix = found.groups()
    if exponent:
        return float(number + exponent)
    return float(number) * SUFFIXES[suffix] if suffix in SUFFIXES else None


@dataclass(frozen=True)
class ComponentStatus:
    component: Component
    pods: tuple[Pod, ...]  # the ones meant to be running
    failed: tuple[Pod, ...]  # Failed ones Kubernetes keeps around, such as evicted pods
    memory_used: float | None  # bytes; None without metrics for every pod

    @property
    def ready(self) -> int:
        return sum(pod.ready for pod in self.pods)

    @property
    def healthy(self) -> bool:
        return bool(self.pods) and self.ready == len(self.pods)

    @property
    def restarts(self) -> int:
        return sum(c.restart_count for pod in self.pods for c in pod.status.containers)

    @property
    def last_oom_killed(self) -> bool:
        """Whether a container's last restart was the kernel killing it over its memory limit. It stays so
        until the next restart, however long ago that was."""
        return any(
            c.last_state.terminated is not None and c.last_state.terminated.reason == "OOMKilled"
            for pod in self.pods
            for c in pod.status.containers
        )

    @property
    def memory_limit(self) -> float | None:
        """The sum of its containers' limits; None if one has none."""
        limits = [quantity(c.resources.limits.get("memory")) for pod in self.pods for c in pod.spec.containers]
        return sum(limit for limit in limits if limit is not None) if limits and None not in limits else None

    def why_not_ready(self) -> str:
        """Kubernetes' reason for the first pod that isn't ready, such as CrashLoopBackOff."""
        pod = next((pod for pod in self.pods if not pod.ready), None)
        return "" if pod is None else pod_reason(pod)


def pod_reason(pod: Pod) -> str:
    for container in pod.status.containers:  # init containers first: they block the rest
        state = container.state.waiting or container.state.terminated
        if state is not None and state.reason:
            return state.reason
    unscheduled = next((c for c in pod.status.conditions if c.type == "PodScheduled" and c.status == "False"), None)
    if unscheduled is not None:
        return unscheduled.reason or "not scheduled"
    return pod.status.phase or "starting"


def assess(pods: Sequence[Pod], metrics: Sequence[PodMetrics] | None) -> list[ComponentStatus]:
    """Each component's pods and the memory they use now. Finished Job pods and ones shutting down don't
    count; Failed ones are kept apart, since they never run again but stay until deleted."""
    usage: dict[tuple[str, str], float | None] = {}
    for m in metrics or ():
        used = [quantity(c.usage.get("memory")) for c in m.containers]
        usage[(m.metadata.namespace, m.metadata.name)] = None if None in used else sum(u for u in used if u)
    found: list[ComponentStatus] = []
    for component in COMPONENTS:
        mine = [
            pod
            for pod in pods
            if pod.metadata.namespace == component.namespace
            and pod.matches(component.selector)
            and pod.status.phase != "Succeeded"
            and not pod.terminating
        ]
        running = tuple(pod for pod in mine if pod.status.phase != "Failed")
        failed = tuple(pod for pod in mine if pod.status.phase == "Failed")
        used = [usage.get((pod.metadata.namespace, pod.name)) for pod in running]
        memory = sum(u for u in used if u is not None) if running and None not in used else None
        found.append(ComponentStatus(component, running, failed, memory))
    return found


def unhealthy(statuses: Sequence[ComponentStatus]) -> list[ComponentStatus]:
    """The required components that aren't ready: missing ones too. An optional one only once installed."""
    return [s for s in statuses if not s.healthy and (s.component.required or s.pods)]


def gib(amount: float) -> str:
    return f"{amount / GIB:.1f}"


def memory_cells(status: ComponentStatus) -> tuple[str, Text]:
    """Memory used against the limit, in the limit's unit (MiB below 1 GiB), and the share of it used."""
    used, limit = status.memory_used, status.memory_limit
    if limit is None:
        if used is None:
            return "–", Text("")
        return (f"{gib(used)} GiB" if used >= GIB else f"{used / 2**20:.0f} MiB") + ", no limit", Text("")
    unit, size, digits = ("GiB", GIB, 1) if limit >= GIB else ("MiB", 2**20, 0)
    if used is None:
        return f"? / {limit / size:.{digits}f} {unit}", Text("")
    share = used / limit
    shown = f"{used / size:.{digits}f} / {limit / size:.{digits}f} {unit}"
    return shown, Text(f"{share:.0%}", style="bold yellow" if share >= NEAR_LIMIT else "")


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
    cpu = memory = None
    if metrics is not None:
        cpu, memory = quantity(metrics.usage.get("cpu")), quantity(metrics.usage.get("memory"))
    if cpu is None or memory is None:
        use = "no usage: metrics-server isn't answering"
    else:
        use = f"in use: CPU {cpu:.1f} cores, memory {gib(memory)} GiB"
    return [("node ", "bold"), f"{node.metadata.name} ", state, f" · {use}"]


def capacity_note(node: Node) -> str | None:
    """For the lab's own minikube: with the docker driver the node reports the Docker host's CPUs and
    memory, not the smaller cap `setup cluster` gives its container, so `kubectl top` overstates the room."""
    cpus, memory = quantity(node.status.allocatable.get("cpu")), quantity(node.status.allocatable.get("memory"))
    if cpus is None or memory is None or (cpus <= CLUSTER_CPUS and memory <= CLUSTER_MEMORY_GIB * GIB):
        return None
    return (
        f"The node reports {cpus:g} CPUs and {gib(memory)} GiB, the Docker host's: more than the {CLUSTER_CPUS} "
        f"CPUs and {CLUSTER_MEMORY_GIB} GiB `setup cluster` gives minikube, so `kubectl top`'s percentages "
        "overstate the room."
    )


def metrics_items(kube: Kube, kind: str) -> list[object] | None:
    """metrics-server's current usage of every pod or node; None while it isn't answering."""
    try:
        items: list[object] = json.loads(kube.kubectl("get", "--raw", f"/apis/metrics.k8s.io/v1beta1/{kind}"))["items"]
    except LabError:
        return None
    return items


def pod_metrics(kube: Kube) -> list[PodMetrics] | None:
    items = metrics_items(kube, "pods")
    return None if items is None else [PodMetrics.model_validate(item) for item in items]


def node_metrics(kube: Kube) -> dict[str, NodeMetrics]:
    found = (NodeMetrics.model_validate(item) for item in metrics_items(kube, "nodes") or ())
    return {m.metadata.name: m for m in found}


def run(kube: Kube) -> bool:
    """Print the status; whether every node and required component is ready."""
    kube.require_context()  # its own message, pointing at `setup cluster`
    try:
        nodes = [Node.model_validate(n) for n in kube.kubectl_json("--request-timeout=10s", "get", "nodes")["items"]]
    except LabError as error:
        detail = str(error).strip().splitlines()
        raise LabError(
            f"the cluster behind kube context {kube.location.kube_context!r} doesn't answer; is it running? "
            f"`minikube start -p {kube.location.minikube_profile}` starts it" + (f" ({detail[-1]})" if detail else "")
        ) from error
    pods = [Pod.model_validate(p) for p in kube.kubectl_json("get", "pods", "--all-namespaces")["items"]]
    usage = pod_metrics(kube)
    by_node = node_metrics(kube)

    report.line(("context ", "bold"), kube.location.kube_context)
    for node in nodes:
        report.line(*node_line(node, by_node.get(node.metadata.name)))
        note = capacity_note(node) if kube.location.kube_context == DEFAULT_CONTEXT else None
        if note:
            report.note(note)
    statuses = assess(pods, usage)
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
            required = component.required
            missing = Text("no pods", style="bold red") if required else Text("no pods (optional)", style="dim")
            table.add_row(name, "–", "–", missing, "")
            continue
        ready = Text(f"{status.ready}/{len(status.pods)}", style="" if status.healthy else "bold red")
        restarts = Text(str(status.restarts))
        if status.last_oom_killed:
            restarts.append(", last OOMKilled", style="bold yellow")
        table.add_row(name, ready, restarts, *memory_cells(status))
    report.show(table)
    report.note(
        memory_total(statuses)
        if usage is not None
        else "No memory use: metrics-server isn't answering (`kubectl top pods` says why)."
    )
    for status in statuses:
        for pod in status.failed:
            report.note(
                f"{status.component.name} has a {pod.status.reason or 'Failed'} pod left over, which no longer runs: "
                f"`kubectl -n {pod.metadata.namespace} delete pod {pod.name}` clears it."
            )
    failing = unhealthy(statuses)
    down = [node.metadata.name for node in nodes if not node.ready]
    if not failing and not down:
        report.line(("✓ ", "bold green"), "the node and every installed component are ready")
        return True
    problems = [f"node {name}" for name in down] + [
        f"{s.component.name} ({s.ready}/{len(s.pods)} ready: {s.why_not_ready()})"
        if s.pods
        else f"{s.component.name} (no pods; `setup {s.component.setup}` installs it)"
        for s in failing
    ]
    report.line(("✗ not ready: ", "bold red"), ", ".join(problems))
    return False
