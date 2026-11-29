"""The two kinds of record, and validators for the nulls APIs send."""

from pydantic import BaseModel, BeforeValidator, ConfigDict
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
