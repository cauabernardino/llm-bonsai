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


class Team(Record):
    """A gateway team with one long-lived virtual key, saved to .env as `env_var`."""

    alias: str
    env_var: str
    models: tuple[str, ...]
    rpm_limit: int
    max_budget: float

    def key_limits(self) -> dict[str, Any]:
        return {"models": list(self.models), "rpm_limit": self.rpm_limit, "max_budget": self.max_budget}


class PodCondition(ApiRecord):
    type: str
    status: str


class PodStatus(ApiRecord):
    conditions: Annotated[tuple[PodCondition, ...], null_as(())] = ()


class PodMetadata(ApiRecord):
    name: str
    deletion_timestamp: datetime | None = None


class GatewayPod(ApiRecord):
    """A gateway pod, as `kubectl get pods -o json` lists it."""

    metadata: PodMetadata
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
