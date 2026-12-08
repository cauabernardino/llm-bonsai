"""The cluster and each piece of the platform, as Kubernetes sees them; on request, whether each model group answers.

The pods are read-only and kubectl only: no port-forwards, so it works while the gateway or Langfuse is down. A
rollout counts as not ready while its new pod starts, so `status` right after `apply` can fail for a minute. Asking
the model groups (`check_models`) goes through the gateway and sends each a real request.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import httpx

from llm_bonsai.catalog import COMPONENTS, OLLAMA
from llm_bonsai.clients.gateway import Gateway
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.host_config import Cluster
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Event, Node, NodeMetrics, Pod, PodMetrics, Reason
from llm_bonsai.models.lab import Component
from llm_bonsai.models.ollama import Loaded, LoadedModel

QUANTITY = re.compile(r"\+?(\d+\.?\d*|\.\d+)(?:([eE][+-]?\d+)|([a-zA-Z]*))")
SUFFIXES = {
    "": 1.0,
    "n": 1e-9, "u": 1e-6, "m": 1e-3,
    "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
}  # fmt: skip
GIB = 2**30
WARNINGS_SHOWN = 3  # per component that isn't ready
LONG_AGO = datetime.min.replace(tzinfo=UTC)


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
    warnings: tuple[Event, ...] = ()  # the latest about its pods, newest first; only fetched while it isn't ready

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

    @property
    def last_exit(self) -> Reason | None:
        """How the most recent of its containers to stop ended, before Kubernetes restarted it: OOMKilled, or Error
        with an exit code. It stays until the next restart, however long ago that was."""
        exits = [c.last_state.terminated for pod in self.pods for c in pod.status.containers if c.last_state.terminated]
        return max(exits, key=lambda ended: ended.finished_at or LONG_AGO, default=None)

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


def pod_warnings(events: Sequence[Event], pods: Sequence[Pod]) -> tuple[Event, ...]:
    """The latest Warning events about these pods, newest first, each reason and message once."""
    names = {(pod.metadata.namespace, pod.name) for pod in pods}
    about = [
        event
        for event in events
        if event.type == "Warning"
        and event.involved_object.kind == "Pod"
        and (event.involved_object.namespace, event.involved_object.name) in names
    ]
    latest: dict[tuple[str, str], Event] = {}
    for event in sorted(about, key=lambda event: event.seen or LONG_AGO, reverse=True):
        latest.setdefault((event.reason, event.message), event)
    return tuple(latest.values())[:WARNINGS_SHOWN]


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
    loaded: tuple[LoadedModel, ...] | None = None  # the models in Ollama's memory; None while it can't say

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
    statuses = assess(pods, usage)
    if any(status.pods for status in unhealthy(statuses)):
        listed = kube.kubectl_json("get", "events", "--all-namespaces", "--field-selector", "type=Warning")["items"]
        events = [Event.model_validate(event) for event in listed]
        statuses = [
            replace(status, warnings=pod_warnings(events, status.pods)) if not status.healthy else status
            for status in statuses
        ]
    return Snapshot(nodes, node_metrics(kube), statuses, usage is not None, loaded_models(kube, statuses))


def loaded_models(kube: Kube, statuses: Sequence[ComponentStatus]) -> tuple[LoadedModel, ...] | None:
    """What Ollama holds in memory, through the API server: no port-forward. Only asked once it's ready."""
    if not any(status.component.namespace == OLLAMA.namespace and status.healthy for status in statuses):
        return None
    try:
        return Loaded.model_validate(kube.service_get(OLLAMA, "/api/ps")).models
    except LabError:
        return None


@dataclass(frozen=True)
class ModelHealth:
    group: str
    asked: bool  # a provider's group isn't
    errors: tuple[str, ...] = ()  # why it didn't answer; empty when it did

    @property
    def healthy(self) -> bool:
        return self.asked and not self.errors


def check_models(gateway: Gateway, config: LabConfig) -> list[ModelHealth]:
    """Whether each model group answers, through the gateway: a real request to each of Ollama's. A provider's group
    isn't asked, since that would spend money. A gateway that doesn't answer is every asked group's error, so the
    rest of `status` still shows."""
    local = [group.name for group in config.models if group.ollama]
    try:
        with gateway.admin() as admin:
            errors = {name: tuple(admin.model_health(name)) for name in local}
    except (LabError, httpx.HTTPError) as error:
        down = (f"the gateway didn't answer: {str(error) or type(error).__name__}",)
        errors = dict.fromkeys(local, down)
    return [
        ModelHealth(group.name, asked=group.name in errors, errors=errors.get(group.name, ()))
        for group in config.models
    ]


def model_problems(models: Sequence[ModelHealth]) -> list[str]:
    return [f"model group {model.group} ({model.errors[0]})" for model in models if model.errors]


def node_entry(node: Node, metrics: NodeMetrics | None) -> dict[str, object]:
    usage = metrics.usage if metrics else {}
    return {
        "name": node.metadata.name,
        "ready": node.ready,
        "cpu_cores": quantity(usage.get("cpu")),
        "memory_bytes": quantity(usage.get("memory")),
    }


def document(found: Snapshot, models: Sequence[ModelHealth] | None) -> dict[str, object]:
    """The status as JSON for scripts: the same facts as the table, in bytes and cores."""

    def ended(reason: Reason | None) -> dict[str, object] | None:
        if reason is None:
            return None
        finished = reason.finished_at.isoformat() if reason.finished_at else None
        return {"reason": reason.reason, "exit_code": reason.exit_code, "finished_at": finished}

    return {
        "ready": not found.problems() and not model_problems(models or ()),
        "problems": found.problems() + model_problems(models or ()),
        "nodes": [node_entry(node, found.node_metrics.get(node.metadata.name)) for node in found.nodes],
        "components": [
            {
                "name": status.component.name,
                "logs_name": status.component.slug,
                "namespace": status.component.namespace,
                "required": status.component.required,
                "pods": len(status.pods),
                "ready": status.ready,
                "restarts": status.restarts,
                "not_ready_because": status.why_not_ready() or None,
                "last_exit": ended(status.last_exit),
                "memory_used_bytes": status.memory_used,
                "memory_limit_bytes": status.memory_limit,
                "warnings": [
                    {
                        "reason": event.reason,
                        "message": event.message,
                        "count": event.times,
                        "seen": event.seen.isoformat() if event.seen else None,
                    }
                    for event in status.warnings
                ],
            }
            for status in found.statuses
        ],
        "loaded_models": None
        if found.loaded is None
        else [
            {
                "name": model.name,
                "memory_bytes": model.size,
                "gpu_bytes": model.size_vram,
                "context_length": model.context_length,
                "expires_at": model.expires_at.isoformat() if model.expires_at else None,
            }
            for model in found.loaded
        ],
        "models": None
        if models is None
        else [{"group": model.group, "asked": model.asked, "errors": list(model.errors)} for model in models],
    }
