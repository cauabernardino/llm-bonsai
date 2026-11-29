"""Data shared across the package: what the lab is made of, and what comes back from it.

Records only, no I/O. A type used by a single probe lives in that probe instead. Records the
package declares itself are strict; records parsed from an API (`ApiRecord`) take the API's
field names and ignore whatever else it sends.
"""

from datetime import datetime
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field
from pydantic.alias_generators import to_camel


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class ApiRecord(BaseModel):
    """Parsed from JSON with `model_validate`: camelCase keys, extra keys ignored. Lax on purpose, unlike
    `Record`: someone else's JSON may send "413" for 413, and that's still the number we want."""

    model_config = ConfigDict(frozen=True, extra="ignore", alias_generator=to_camel, validate_by_name=True)


def null_as(default: str | float | tuple[()]) -> BeforeValidator:
    """APIs send null for "nothing"; read it as `default` (immutable, so sharing it is safe)."""
    return BeforeValidator(lambda value: default if value is None else value)


NullAsEmptyDict = BeforeValidator(lambda value: {} if value is None else value)  # a new dict each time
# Langfuse sends "" or null for an absent model or prompt.
BlankAsNone = BeforeValidator(lambda value: value or None)


class Service(Record):
    namespace: str
    name: str
    port: int


class Chart(Record):
    """A pinned Helm release. `values` is relative to infra/."""

    release: str
    chart: str
    version: str
    namespace: str
    repo: str | None = None
    values: str | None = None
    create_namespace: bool = False
    wait_timeout: str | None = None  # helm --wait --timeout; None = don't wait


class Member(Record):
    """A team member as the gateway knows it: a user in the team, with a key of its own saved to .env as
    `env_var`. Its limits apply to its key, within the team's."""

    user_id: str
    env_var: str
    models: tuple[str, ...]
    rpm_limit: int | None = None
    max_budget: float | None = None

    def key_limits(self) -> dict[str, Any]:
        # None too: it clears a limit the key had.
        return {"models": list(self.models), "rpm_limit": self.rpm_limit, "max_budget": self.max_budget}


class Component(Record):
    """A piece of the lab `status` reports on: the pods in `namespace` matching `selector`."""

    name: str
    namespace: str
    selector: str  # equality only, such as app=web,tier=front
    setup: str  # the `setup` step that installs it
    required: bool = True


class Team(Record):
    """A gateway team with one long-lived team key, saved to .env as `env_var`, and its members.

    A team's limits are the team's own, shared by all its keys. A probe team keeps them on its team key
    instead (`limits_on_key`), so the throwaway keys the probes make under it aren't held to them.
    """

    alias: str
    env_var: str
    models: tuple[str, ...]
    rpm_limit: int | None = None
    max_budget: float | None = None
    members: tuple[Member, ...] = ()
    limits_on_key: bool = False

    def team_limits(self) -> dict[str, Any]:
        """For the team's own record; None clears a limit."""
        limits = {"rpm_limit": self.rpm_limit, "max_budget": self.max_budget}
        return dict.fromkeys(limits) if self.limits_on_key else limits

    def key_limits(self) -> dict[str, Any]:
        limits = {"rpm_limit": self.rpm_limit, "max_budget": self.max_budget}
        return {"models": list(self.models), **(limits if self.limits_on_key else dict.fromkeys(limits))}


# The user the gateway's master key acts as.
MASTER_KEY_USER = "default_user_id"


class TeamMembership(ApiRecord):
    user_id: str | None = None


class GatewayTeam(ApiRecord):
    """A team as /team/list returns it. Teams made in the LiteLLM UI may have no alias."""

    team_id: str
    team_alias: str | None = None
    members_with_roles: Annotated[tuple[TeamMembership, ...], null_as(())] = ()

    @property
    def member_ids(self) -> set[str]:
        """Its members' user ids, admins included; not the master key's user, which the gateway adds to
        every team it creates."""
        return {m.user_id for m in self.members_with_roles if m.user_id and m.user_id != MASTER_KEY_USER}


class KeyInfo(ApiRecord):
    spend: Annotated[float, null_as(0.0)] = 0.0
    blocked: Annotated[bool, null_as(False)] = False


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


class SpendMetrics(ApiRecord):
    """What the gateway counted for some slice of a day's traffic (LiteLLM's daily activity)."""

    api_requests: int = 0
    failed_requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    spend: float = 0.0

    def __add__(self, other: "SpendMetrics") -> "SpendMetrics":
        return SpendMetrics(**{name: getattr(self, name) + getattr(other, name) for name in SpendMetrics.model_fields})

    def __sub__(self, other: "SpendMetrics") -> "SpendMetrics":
        return SpendMetrics(**{name: getattr(self, name) - getattr(other, name) for name in SpendMetrics.model_fields})

    def __bool__(self) -> bool:
        """Whether it counts anything; float sums leave crumbs of spend, so those don't count."""
        return (
            any(getattr(self, name) for name in SpendMetrics.model_fields if name != "spend") or abs(self.spend) > 1e-9
        )


class KeyMetadata(ApiRecord):
    key_alias: str | None = None
    team_id: str | None = None
    user_id: str | None = None
    key_exists: bool = True


class KeyActivity(ApiRecord):
    metrics: SpendMetrics
    metadata: KeyMetadata = KeyMetadata()


class EntityMetadata(ApiRecord):
    team_alias: str | None = None  # None for a team without one, and for a deleted team


class Activity(ApiRecord):
    """One team, end user or model group's traffic for a day, and the keys it came through."""

    metrics: SpendMetrics
    metadata: Annotated[EntityMetadata, NullAsEmptyDict] = EntityMetadata()
    api_key_breakdown: Annotated[dict[str, KeyActivity], NullAsEmptyDict] = Field(
        default_factory=dict[str, KeyActivity]
    )


class Breakdown(ApiRecord):
    entities: Annotated[dict[str, Activity], NullAsEmptyDict] = Field(default_factory=dict[str, Activity])
    model_groups: Annotated[dict[str, Activity], NullAsEmptyDict] = Field(default_factory=dict[str, Activity])


class DailyActivity(ApiRecord):
    """A day of /team or /customer daily activity. Entities are team ids (or "Unassigned" for keys in no
    team, such as the master key), or end-user ids."""

    date: str
    breakdown: Breakdown = Breakdown()


class Observation(ApiRecord):
    """One span or generation as Langfuse recorded it (/api/public/v2/observations)."""

    id: str
    trace_id: str
    parent_id: Annotated[str | None, BlankAsNone] = Field(default=None, alias="parentObservationId")
    type: str  # "SPAN", "GENERATION", "RETRIEVER", ...
    name: Annotated[str, null_as("")] = ""
    start_time: AwareDatetime  # probes subtract these, and naive and aware datetimes don't mix
    level: str  # "DEFAULT", or "ERROR" for a failed call
    latency: Annotated[float, null_as(0.0)] = 0.0  # seconds
    model: Annotated[str | None, BlankAsNone] = None
    status_message: Annotated[str, null_as("")] = ""
    total_tokens: Annotated[int, null_as(0)] = Field(default=0, alias="totalUsage")
    total_cost: Annotated[float, null_as(0.0)] = 0.0
    prompt_name: Annotated[str | None, BlankAsNone] = None
    prompt_version: int | None = None
    metadata: Annotated[dict[str, Any], NullAsEmptyDict] = Field(default_factory=dict[str, Any])

    @property
    def tags(self) -> list[str]:
        return list(self.metadata.get("attributes.langfuse.trace.tags", []))


class Attempt(Record):
    """One request sent by the load generator."""

    started: float  # seconds since the run began
    latency: float
    ttft: float | None
    error: str | None
