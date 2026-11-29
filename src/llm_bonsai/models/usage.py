"""The gateway's daily activity: requests, tokens and spend per team, end user or model group."""

from typing import Annotated

from pydantic import Field

from llm_bonsai.models.base import ApiRecord, NullAsEmptyDict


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
