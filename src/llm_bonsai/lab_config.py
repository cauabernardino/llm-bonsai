"""The lab config: `bonsai.toml` in the lab home, written by hand (`config init` starts one) and read by the CLI.

Without the file, the built-in defaults apply, and they are what every probe is written against.
Reading is strict: an unknown key or a wrong type is an error naming the file and the key, so a
typo can't fall back to a default unnoticed.

Every file states its schema `version`. A file from an older llm-bonsai is upgraded in memory one
version at a time (UPGRADES), and one from a newer llm-bonsai is refused.
"""

import ipaddress
import re
import socket
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Self, cast, get_args

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, ValidationError, model_validator

from llm_bonsai import report
from llm_bonsai.errors import LabError

FILE_NAME = "bonsai.toml"
VERSION = 1
# UPGRADES[n] turns a version-n document into a version-(n + 1) one. Empty until the schema first changes.
UPGRADES: Mapping[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}

# A DNS name: dot-separated labels of letters, digits and inner hyphens. An IPv4 address matches too.
HOSTNAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*")
# `kubectl port-forward` listens on exactly these, not on the rest of 127.0.0.0/8.
PORT_FORWARD_ADDRESSES = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}


class Table(BaseModel):
    """A table of the file: unknown keys and wrong types are errors, never silently a default."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


def host_name(domain: str) -> str:
    if len(domain) > 253 or not HOSTNAME.fullmatch(domain):
        raise ValueError("must be a host name such as localhost (or an IPv4 address)")
    return domain


def lowercase(value: object) -> object:
    return value.lower() if isinstance(value, str) else value


Domain = Annotated[str, BeforeValidator(lowercase), AfterValidator(host_name)]


def unprivileged_port(port: int) -> int:
    # Below 1024 only root may listen, so `ui` couldn't forward to it.
    if not 1024 <= port <= 65535:
        raise ValueError("must be between 1024 and 65535")
    return port


Port = Annotated[int, AfterValidator(unprivileged_port)]


class Ports(Table):
    """The local ports `llm-bonsai ui` serves each page on."""

    langfuse: Port = 3000
    gateway: Port = 4000
    prometheus: Port = 9090

    @model_validator(mode="after")
    def different(self) -> Self:
        if len(set(self.model_dump().values())) < len(type(self).model_fields):
            raise ValueError(f"must be three different ports, not {self.model_dump()}")
        return self


class Access(Table):
    """How people reach the lab's web pages. See docs/adr/0001: port-forwards on loopback, for now."""

    domain: Domain = "localhost"
    ports: Ports = Ports()

    def url(self, port: int, path: str = "") -> str:
        return f"http://{self.domain}:{port}{path}"

    @property
    def langfuse_url(self) -> str:
        """Also Langfuse's NEXTAUTH_URL: it only accepts logins on this exact URL."""
        return self.url(self.ports.langfuse)


class Settings(Table):
    """Every table of the file: a new one is added here, and nowhere else."""

    access: Access = Access()


class Document(Settings):
    """What bonsai.toml holds, in the current schema version."""

    version: int


class LabConfig(Settings):
    """The effective lab config: the file's values, and the defaults for what it leaves out."""

    path: Path | None = None  # None when there is no file and every value is a default
    set_in_file: frozenset[str] = frozenset()  # the dotted keys the file sets


def settings_of(model: Settings) -> dict[str, Any]:
    """The tables of a Document or LabConfig, as validated models."""
    return {name: getattr(model, name) for name in Settings.model_fields}


# Which setup step applies each key once it changes, for `config show`.
APPLIED_BY = {
    "access.domain": "setup langfuse, then ui",
    "access.ports.langfuse": "setup langfuse, then ui",
    "access.ports.gateway": "ui",
    "access.ports.prometheus": "ui",
}


def load(home: Path) -> LabConfig:
    """The lab config in `home`, or the defaults when there is no file."""
    path = home / FILE_NAME
    if not path.is_file():
        return LabConfig()
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise LabError(f"{path}: {error}") from error
    try:
        document = Document.model_validate(upgrade(path, raw))
    except ValidationError as error:
        raise problem(path, error) from None
    set_in_file = keys_set(document) - {"version"}
    return LabConfig(**settings_of(document), path=path, set_in_file=frozenset(set_in_file))


def upgrade(path: Path, document: dict[str, Any]) -> dict[str, Any]:
    """The document in the current schema version."""
    version = document.get("version")
    if version is None:
        raise LabError(f"{path}: no schema version; add `version = {VERSION}` as its first line")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise LabError(f"{path}: version must be a positive integer, not {version!r}")
    if version > VERSION:
        raise LabError(
            f"{path} uses schema version {version}, and this llm-bonsai reads up to version {VERSION}: "
            "upgrade llm-bonsai"
        )
    if version < VERSION:
        # On stderr: `config show --format toml > bonsai.toml` is how the file gets upgraded.
        report.err_console.print(
            f"{path} uses schema version {version}; read as version {VERSION}. "
            "`llm-bonsai config show --format toml` prints it in the current version.",
            style="dim",
            soft_wrap=True,
        )
    while version < VERSION:
        document = {**UPGRADES[version](document), "version": version + 1}
        version += 1
    return document


def problem(path: Path, error: ValidationError) -> LabError:
    """The first thing wrong with the file, in its own terms: the key, and what was there."""
    first = error.errors()[0]
    key = dotted(first["loc"])
    if first["type"] == "extra_forbidden":
        expected = ", ".join(table_at(first["loc"][:-1]).model_fields)
        return LabError(f"{path}: unknown key {key} (expected one of: {expected})")
    if first["type"] == "model_type":
        return LabError(f"{path}: {key} must be a table, not {first['input']!r}")
    if first["type"] == "missing":
        return LabError(f"{path}: {key} is required")
    # "Value error, must be …" from our own validators, "Input should be a valid integer" from pydantic's.
    message = first["msg"].removeprefix("Value error, ").replace("Input should be", "should be")
    if not key:  # a check across tables: its message names the keys itself
        return LabError(f"{path}: {message}")
    # A model validator's message already says what it found in its table.
    found = "" if first["type"] == "value_error" and isinstance(first["input"], dict) else f", not {first['input']!r}"
    return LabError(f"{path}: {key} {message}{found}")


def dotted(loc: tuple[int | str, ...]) -> str:
    """A location as the file's reader would write it: `teams[0].models`."""
    return "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in loc).removeprefix(".")


def table_at(loc: tuple[int | str, ...]) -> type[BaseModel]:
    """The model behind a table of the file, by its location from the top (array indexes skipped)."""
    model: type[BaseModel] = Document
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


def document(config: LabConfig) -> dict[str, Any]:
    """The effective config as a current-version document, defaults included."""
    return Document(version=VERSION, **settings_of(config)).model_dump()


def settings(config: LabConfig) -> list[tuple[str, str, bool]]:
    """Every setting as (dotted key, value, set in the file), for `config show`."""
    rows: list[tuple[str, str, bool]] = []

    def walk(prefix: str, table: Mapping[str, object]) -> None:
        for key, value in table.items():
            if isinstance(value, Mapping):
                walk(f"{prefix}{key}.", cast(Mapping[str, object], value))
            else:
                rows.append((f"{prefix}{key}", str(value), f"{prefix}{key}" in config.set_in_file))

    walk("", {key: value for key, value in document(config).items() if key != "version"})
    return rows


def resolves_to_port_forwards(domain: str) -> bool | None:
    """Whether every address `domain` resolves to on this machine is one the port-forwards listen on;
    None if it doesn't resolve at all."""
    try:
        infos = socket.getaddrinfo(domain, None)
    except socket.gaierror:
        return None
    addresses = {ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos}
    return bool(addresses) and addresses <= PORT_FORWARD_ADDRESSES


def domain_warning(domain: str) -> str | None:
    """Why the lab's pages can't be reached on `domain`, if they can't."""
    if domain == "localhost" or domain.endswith(".localhost"):
        return None  # browsers resolve these to loopback themselves
    reachable = resolves_to_port_forwards(domain)
    if reachable:
        return None
    where = "doesn't resolve on this machine" if reachable is None else "resolves to an address `ui` doesn't listen on"
    return f"{domain} {where}; map it to 127.0.0.1 in /etc/hosts, the only address the lab listens on."


STARTER = f"""\
# The lab config for llm-bonsai. Every key is optional: a missing one keeps the default shown here.
# `llm-bonsai config show` prints the effective config and which setup step applies each change.
version = {VERSION}

[access]
# The host name the lab's web pages are reached on. Port-forwards listen only on this machine's
# loopback address, so the name must resolve there: localhost, or a name you map to 127.0.0.1 in
# /etc/hosts (browsers resolve *.localhost to loopback by themselves).
domain = "localhost"

[access.ports]
# The local ports `llm-bonsai ui` serves each page on. Langfuse only accepts logins on the exact
# URL it was installed with, so after changing its port or the domain run `llm-bonsai setup langfuse`.
langfuse = 3000
gateway = 4000
prometheus = 9090
"""
