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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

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


@dataclass(frozen=True)
class Ports:
    """The local ports `llm-bonsai ui` serves each page on."""

    langfuse: int = 3000
    gateway: int = 4000
    prometheus: int = 9090


@dataclass(frozen=True)
class Access:
    """How people reach the lab's web pages. See docs/adr/0001: port-forwards on loopback, for now."""

    domain: str = "localhost"
    ports: Ports = field(default_factory=Ports)

    def url(self, port: int, path: str = "") -> str:
        return f"http://{self.domain}:{port}{path}"

    @property
    def langfuse_url(self) -> str:
        """Also Langfuse's NEXTAUTH_URL: it only accepts logins on this exact URL."""
        return self.url(self.ports.langfuse)


@dataclass(frozen=True)
class LabConfig:
    access: Access = field(default_factory=Access)
    path: Path | None = None  # None when there is no file and every value is a default
    set_in_file: frozenset[str] = frozenset()  # the dotted keys the file sets


# Which setup step applies each key once it changes, for `config show`.
APPLIED_BY = {
    "access.domain": "setup langfuse, then ui",
    "access.ports.langfuse": "setup langfuse, then ui",
    "access.ports.gateway": "ui",
    "access.ports.prometheus": "ui",
}


class Section:
    """One table of the file: refuses keys it doesn't know, type-checks the ones it reads, and records
    which were set."""

    def __init__(self, file: Path, raw: object, prefix: str, set_in_file: set[str], allowed: set[str]) -> None:
        self.file, self.prefix, self.set_in_file = file, prefix, set_in_file
        if not isinstance(raw, dict):
            raise self.error(f"{prefix.rstrip('.') or 'the file'} must be a table")
        self.raw: dict[str, Any] = raw
        unknown = sorted(set(self.raw) - allowed)
        if unknown:
            raise self.error(f"unknown key {prefix}{unknown[0]} (expected one of: {', '.join(sorted(allowed))})")

    def error(self, message: str) -> LabError:
        return LabError(f"{self.file}: {message}")

    def table(self, key: str, allowed: set[str]) -> "Section":
        return Section(self.file, self.raw.get(key, {}), f"{self.prefix}{key}.", self.set_in_file, allowed)

    def string(self, key: str, default: str) -> str:
        return self._read(key, str, "a string", default)

    def integer(self, key: str, default: int) -> int:
        return self._read(key, int, "an integer", default)

    def _read[T](self, key: str, kind: type[T], described: str, default: T) -> T:
        if key not in self.raw:
            return default
        value = self.raw[key]
        # bool is a subclass of int, but `port = true` is a mistake, not 1.
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise self.error(f"{self.prefix}{key} must be {described}, not {value!r}")
        self.set_in_file.add(f"{self.prefix}{key}")
        return value


def load(home: Path) -> LabConfig:
    """The lab config in `home`, or the defaults when there is no file."""
    path = home / FILE_NAME
    if not path.is_file():
        return LabConfig()
    try:
        document = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise LabError(f"{path}: {error}") from error
    return parse(path, upgrade(path, document))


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


def parse(path: Path, document: dict[str, Any]) -> LabConfig:
    set_in_file: set[str] = set()
    root = Section(path, document, "", set_in_file, {"version", "access"})
    access = root.table("access", {"domain", "ports"})
    ports = access.table("ports", {"langfuse", "gateway", "prometheus"})
    defaults = Ports()
    config = LabConfig(
        access=Access(
            domain=access.string("domain", Access().domain).lower(),
            ports=Ports(
                langfuse=ports.integer("langfuse", defaults.langfuse),
                gateway=ports.integer("gateway", defaults.gateway),
                prometheus=ports.integer("prometheus", defaults.prometheus),
            ),
        ),
        path=path,
        set_in_file=frozenset(set_in_file),
    )
    validate(path, config)
    return config


def validate(path: Path, config: LabConfig) -> None:
    access = config.access
    if len(access.domain) > 253 or not HOSTNAME.fullmatch(access.domain):
        raise LabError(
            f"{path}: access.domain must be a host name such as localhost (or an IPv4 address), not {access.domain!r}"
        )
    ports: dict[str, int] = asdict(access.ports)
    for name, port in ports.items():
        # Below 1024 only root may listen, so `ui` couldn't forward to it.
        if not 1024 <= port <= 65535:
            raise LabError(f"{path}: access.ports.{name} must be between 1024 and 65535, not {port}")
    if len(set(ports.values())) < len(ports):
        raise LabError(f"{path}: access.ports must be three different ports, not {ports}")


def document(config: LabConfig) -> dict[str, Any]:
    """The effective config as a current-version document, defaults included."""
    return {"version": VERSION, "access": asdict(config.access)}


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
