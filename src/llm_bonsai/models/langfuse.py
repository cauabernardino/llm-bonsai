"""What Langfuse recorded."""

from typing import Annotated, Any

from pydantic import AwareDatetime, Field

from llm_bonsai.models.base import ApiRecord, BlankAsNone, NullAsEmptyDict, null_as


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
