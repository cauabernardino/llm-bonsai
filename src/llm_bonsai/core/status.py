"""The cluster and each piece of the platform, as Kubernetes sees them.

Read-only and kubectl only: no port-forwards, so it works while the gateway or Langfuse is down.
Whether they answer requests is `probe smoke`'s job. A rollout counts as not ready while its new
pod starts, so `status` right after `apply` can fail for a minute.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.host_config import Cluster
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
        if state is not None and state.reason and state.reason != "Completed":  # one that finished isn't why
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


def capacity_note(node: Node, cluster: Cluster) -> str | None:
    """For the platform's own minikube: with the docker driver the node reports the Docker host's CPUs and
    memory, not the smaller cap `host up` gives its container, so `kubectl top` overstates the room."""
    cpus, memory = quantity(node.status.allocatable.get("cpu")), quantity(node.status.allocatable.get("memory"))
    if cpus is None or memory is None or (cpus <= cluster.cpus and memory <= cluster.memory_gib * GIB):
        return None
    return (
        f"The node reports {cpus:g} CPUs and {gib(memory)} GiB, the Docker host's: more than the {cluster.cpus} "
        f"CPUs and {cluster.memory_gib} GiB `host up` gives minikube, so `kubectl top`'s percentages "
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


@dataclass(frozen=True)
class Snapshot:
    nodes: list[Node]
    node_metrics: dict[str, NodeMetrics]
    statuses: list[ComponentStatus]
    measured: bool  # whether metrics-server answered for the pods

    def problems(self) -> list[str]:
        """What isn't ready: nodes, then required components (and installed optional ones)."""
        down = [f"node {node.metadata.name}" for node in self.nodes if not node.ready]
        return down + [
            f"{s.component.name} ({s.ready}/{len(s.pods)} ready: {s.why_not_ready()})"
            if s.pods
            else f"{s.component.name} (no pods; {installed_by(s.component.step)} installs it)"
            for s in unhealthy(self.statuses)
        ]


def installed_by(step: str) -> str:
    if step == "cluster":
        return "`llm-bonsai host up`"
    if step == "prometheus":
        return "`[prometheus] enabled = true` in the lab config, then `llm-bonsai apply`,"
    return "`llm-bonsai apply`"


def snapshot(kube: Kube) -> Snapshot:
    """Nodes, pods and their memory now. Read-only, from kubectl alone."""
    kube.require_context()  # its own message, pointing at `host up`
    try:
        nodes = [Node.model_validate(n) for n in kube.kubectl_json("--request-timeout=10s", "get", "nodes")["items"]]
    except LabError as error:
        if not kube.location.on_lab_host:
            raise  # Kube already says whether the lab host answered; minikube isn't on this machine
        detail = str(error).strip().splitlines()
        raise LabError(
            f"the cluster behind kube context {kube.location.kube_context!r} doesn't answer; is it running? "
            f"`minikube start -p {kube.location.minikube_profile}` starts it" + (f" ({detail[-1]})" if detail else "")
        ) from error
    pods = [Pod.model_validate(p) for p in kube.kubectl_json("get", "pods", "--all-namespaces")["items"]]
    usage = pod_metrics(kube)
    return Snapshot(nodes, node_metrics(kube), assess(pods, usage), usage is not None)
