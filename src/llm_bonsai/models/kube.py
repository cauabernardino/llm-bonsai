"""Pods, nodes and their metrics, as kubectl and metrics-server return them."""

from datetime import datetime
from typing import Annotated

from pydantic import Field

from llm_bonsai.models.base import ApiRecord, NullAsEmptyDict, null_as


class Condition(ApiRecord):
    type: str
    status: str
    reason: str | None = None  # Unschedulable, …


Conditions = Annotated[tuple[Condition, ...], null_as(())]
StrMap = Annotated[dict[str, str], NullAsEmptyDict]


class Reason(ApiRecord):
    reason: str | None = None  # CrashLoopBackOff, ImagePullBackOff, OOMKilled, Error, …


class ContainerState(ApiRecord):
    waiting: Reason | None = None
    terminated: Reason | None = None


class ContainerStatus(ApiRecord):
    restart_count: int = 0
    state: ContainerState = ContainerState()
    last_state: ContainerState = ContainerState()


ContainerStatuses = Annotated[tuple[ContainerStatus, ...], null_as(())]


class PodStatus(ApiRecord):
    phase: str = ""  # Pending, Running, Succeeded, Failed
    reason: str | None = None  # Evicted, for a Failed pod
    conditions: Conditions = ()
    init_container_statuses: ContainerStatuses = ()
    container_statuses: ContainerStatuses = ()

    @property
    def containers(self) -> tuple[ContainerStatus, ...]:
        """Init containers first, the order they run in."""
        return self.init_container_statuses + self.container_statuses


class Resources(ApiRecord):
    limits: StrMap = Field(default_factory=dict[str, str])  # quantities, such as {"memory": "2560Mi"}


class Container(ApiRecord):
    resources: Resources = Resources()


class PodSpec(ApiRecord):
    containers: tuple[Container, ...] = ()


class ObjectMetadata(ApiRecord):
    name: str
    namespace: str = ""
    labels: StrMap = Field(default_factory=dict[str, str])
    deletion_timestamp: datetime | None = None


class Pod(ApiRecord):
    """A pod, as `kubectl get pods -o json` lists it."""

    metadata: ObjectMetadata
    spec: PodSpec = PodSpec()
    status: PodStatus = PodStatus()

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def ready(self) -> bool:
        return any(c.type == "Ready" and c.status == "True" for c in self.status.conditions)

    @property
    def terminating(self) -> bool:
        return self.metadata.deletion_timestamp is not None

    def matches(self, selector: str) -> bool:
        """Whether the pod carries every label of an equality selector such as `app=web,tier=front`."""
        wanted = dict(pair.split("=", 1) for pair in selector.split(","))
        return wanted.items() <= self.metadata.labels.items()


class NodeStatus(ApiRecord):
    allocatable: StrMap = Field(default_factory=dict[str, str])
    conditions: Conditions = ()


class Node(ApiRecord):
    metadata: ObjectMetadata
    status: NodeStatus = NodeStatus()

    @property
    def ready(self) -> bool:
        return any(c.type == "Ready" and c.status == "True" for c in self.status.conditions)


class ContainerMetrics(ApiRecord):
    usage: StrMap = Field(default_factory=dict[str, str])  # quantities: {"cpu": "250m", "memory": "1200Mi"}


class PodMetrics(ApiRecord):
    """A pod's current usage, from metrics-server (/apis/metrics.k8s.io/v1beta1/pods)."""

    metadata: ObjectMetadata
    containers: tuple[ContainerMetrics, ...] = ()


class NodeMetrics(ApiRecord):
    metadata: ObjectMetadata
    usage: StrMap = Field(default_factory=dict[str, str])
