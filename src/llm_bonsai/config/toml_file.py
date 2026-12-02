"""Strict, versioned TOML files: the lab config and eval suites.

Each is read into frozen pydantic models that refuse unknown keys and wrong types, and states its schema
`version`. An older version is upgraded in memory one step at a time; a newer one is refused.
"""

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError

from llm_bonsai.errors import LabError

Upgrades = Mapping[int, Callable[[dict[str, Any]], dict[str, Any]]]  # [n]: a version-n document to n + 1


class Table(BaseModel):
    """A table of the file: unknown keys and wrong types are errors, never silently a default."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


def unprivileged_port(port: int) -> int:
    # Below 1024 only root may listen, so `ui` couldn't forward to it, nor Docker publish it for every user.
    if not 1024 <= port <= 65535:
        raise ValueError("must be between 1024 and 65535")
    return port


Port = Annotated[int, AfterValidator(unprivileged_port)]


def matching(pattern: re.Pattern[str], described: str) -> AfterValidator:
    def check(value: str | None) -> str | None:
        if value is not None and not pattern.fullmatch(value):  # None: an optional key left out
            raise ValueError(f"must be {described}")
        return value

    return AfterValidator(check)


def schema_version(path: Path, document: dict[str, Any], newest: int) -> int:
    """The `version` a versioned file states, if this llm-bonsai can read it."""
    version = document.get("version")
    if version is None:
        raise LabError(f"{path}: no schema version; add `version = {newest}` as its first line")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise LabError(f"{path}: version must be a positive integer, not {version!r}")
    if version > newest:
        raise LabError(
            f"{path} uses schema version {version}, and this llm-bonsai reads up to version {newest}: "
            "upgrade llm-bonsai"
        )
    return version


def upgraded(path: Path, document: dict[str, Any], newest: int, upgrades: Upgrades) -> tuple[dict[str, Any], int]:
    """The document in the `newest` schema version, and the version the file stated."""
    stated = version = schema_version(path, document, newest)
    while version < newest:
        document = {**upgrades[version](document), "version": version + 1}
        version += 1
    return document, stated


# How a check across a table's keys starts a message about one of them: "members[0].models: …".
INNER_KEY = re.compile(r"[a-z_]+(\[\d+\])?(\.[a-z_]+)*: ")


def problem(path: Path, error: ValidationError, root: type[BaseModel]) -> LabError:
    """The first thing wrong with a strict TOML file, in its own terms: the key, and what was there.
    `root` is the model of the whole file."""
    first = error.errors()[0]
    key = dotted(first["loc"])
    if first["type"] == "extra_forbidden":
        expected = ", ".join(table_at(first["loc"][:-1], root).model_fields)
        return LabError(f"{path}: unknown key {key} (expected one of: {expected})")
    if first["type"] == "model_type":
        return LabError(f"{path}: {key} must be a table, not {first['input']!r}")
    if first["type"] == "tuple_type":
        return LabError(f"{path}: {key} must be an array of tables, written [[{key}]]")
    if first["type"] == "missing":
        return LabError(f"{path}: {key} is required")
    # "Value error, must be …" from our own validators, "Input should be a valid integer" from pydantic's.
    message = first["msg"].removeprefix("Value error, ").replace("Input should be", "should be")
    if not key:  # a check across tables: its message names the keys itself
        return LabError(f"{path}: {message}")
    if first["type"] == "value_error" and isinstance(first["input"], dict):
        # A check across a table's keys: its message says what it found, and may start with the key inside.
        return LabError(f"{path}: {key}.{message}" if INNER_KEY.match(message) else f"{path}: {key} {message}")
    return LabError(f"{path}: {key} {message}, not {first['input']!r}")


def dotted(loc: tuple[int | str, ...]) -> str:
    """A location as the file's reader would write it: `teams[0].models`."""
    return "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc).removeprefix(".")


def table_at(loc: tuple[int | str, ...], root: type[BaseModel]) -> type[BaseModel]:
    """The model behind a table of the file, by its location from the top (array indexes skipped)."""
    model = root
    for part in loc:
        if isinstance(part, int):
            continue
        annotation = model.model_fields[part].annotation
        # A table is a model; an array of tables is a tuple or list of one.
        candidates = (annotation, *get_args(annotation))
        found = next((c for c in candidates if isinstance(c, type) and issubclass(c, BaseModel)), None)
        if found is None:
            raise LookupError(f"{part} isn't a table")
        model = found
    return model


def keys_set(table: BaseModel, prefix: str = "") -> set[str]:
    """The dotted keys the file spelled out, as opposed to the ones left to their defaults."""
    found: set[str] = set()
    for name in table.model_fields_set:
        value = getattr(table, name)
        found |= keys_set(value, f"{prefix}{name}.") if isinstance(value, BaseModel) else {f"{prefix}{name}"}
    return found
