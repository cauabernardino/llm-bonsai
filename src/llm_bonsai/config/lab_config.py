"""The lab config: `bonsai.toml` in the lab home, written by hand (`config init` starts one) and read by the CLI.

Without the file, the built-in defaults apply, and they are what every probe is written against.
Reading is strict: an unknown key or a wrong type is an error naming the file and the key, so a
typo can't fall back to a default unnoticed.

Every file states its schema `version`. A file from an older llm-bonsai is upgraded in memory one
version at a time (UPGRADES), and one from a newer llm-bonsai is refused.
"""

import ipaddress
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self, cast, get_args

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, ValidationError, model_validator

from llm_bonsai import report
from llm_bonsai.catalog import CHAT_BROKEN, PROBE_TEAMS, SCRAPE_KEY_ENV, key_var
from llm_bonsai.config.toml_file import Table, Upgrades, matching, problem, upgraded
from llm_bonsai.errors import LabError

FILE_NAME = "bonsai.toml"
VERSION = 1
UPGRADES: Upgrades = {}  # empty until the schema first changes

# A DNS name: dot-separated labels of letters, digits and inner hyphens. An IPv4 address matches too.
HOSTNAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*")


def host_name(domain: str) -> str:
    if len(domain) > 253 or not HOSTNAME.fullmatch(domain):
        raise ValueError("must be a host name such as localhost (or an IPv4 address)")
    return domain


def is_ip_address(domain: str) -> bool:
    try:
        ipaddress.ip_address(domain)
    except ValueError:
        return False
    return True


def lowercase(value: object) -> object:
    return value.lower() if isinstance(value, str) else value


Domain = Annotated[str, BeforeValidator(lowercase), AfterValidator(host_name)]


def unprivileged_port(port: int) -> int:
    # Below 1024 only root may listen, so `ui` couldn't forward to it.
    if not 1024 <= port <= 65535:
        raise ValueError("must be between 1024 and 65535")
    return port


Port = Annotated[int, AfterValidator(unprivileged_port)]
PageName = Literal["langfuse", "gateway", "prometheus"]
PAGES: tuple[PageName, ...] = get_args(PageName)


class Ports(Table):
    """The local ports `llm-bonsai ui` serves each page on; with network exposure, the ports the lab host
    publishes instead: one for every page over HTTPS, and one for the Kubernetes API."""

    langfuse: Port = 3000
    gateway: Port = 4000
    prometheus: Port = 9090
    https: Port = 8443
    kubernetes: Port = 16443

    @model_validator(mode="after")
    def different(self) -> Self:
        if len(set(self.model_dump().values())) < len(type(self).model_fields):
            raise ValueError(f"must all be different, not {self.model_dump()}")
        return self


class Access(Table):
    """How people reach the lab's web pages: port-forwards on this machine's loopback (local), or an
    ingress with TLS on the lab host's network (network). See docs/adr/0002."""

    exposure: Literal["local", "network"] = "local"
    domain: Domain = "localhost"
    ports: Ports = Ports()

    @model_validator(mode="after")
    def reachable_from_other_machines(self) -> Self:
        if not self.network:
            return self
        if self.domain == "localhost" or self.domain.endswith(".localhost"):
            raise ValueError(
                "domain: every machine resolves localhost to itself; with network exposure, use a name that "
                "resolves to the lab host on your network"
            )
        if is_ip_address(self.domain):
            dashed = self.domain.replace(".", "-")
            raise ValueError(
                f"domain: pages are served on langfuse.<domain> and its siblings, which an IP address can't "
                f"have; use a name, such as {dashed}.sslip.io"
            )
        return self

    @property
    def network(self) -> bool:
        return self.exposure == "network"

    def host(self, page: PageName) -> str:
        """The name the ingress serves a page on, with network exposure."""
        return f"{page}.{self.domain}"

    def url(self, page: PageName, path: str = "") -> str:
        """Where a person opens a page: every URL the lab prints or configures is built here."""
        if self.network:
            return f"https://{self.host(page)}:{self.ports.https}{path}"
        return f"http://{self.domain}:{getattr(self.ports, page)}{path}"

    @property
    def langfuse_url(self) -> str:
        """Also Langfuse's NEXTAUTH_URL: it only accepts logins on this exact URL."""
        return self.url("langfuse")

    @property
    def kubernetes_url(self) -> str:
        """The Kubernetes API as other machines reach it, with network exposure."""
        return f"https://{self.domain}:{self.ports.kubernetes}"


# A model group name clients ask for, and an Ollama model tag such as qwen2.5:1.5b-instruct-q4_K_M
# or hf.co/user/repo:Q4_K_M.
GROUP_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,61}[a-z0-9])?")
OLLAMA_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*(:[A-Za-z0-9._-]+)?")
# A Kubernetes memory quantity in binary units, the ones the lab's limits use.
MEMORY = re.compile(r"[1-9][0-9]*(Ki|Mi|Gi)")


def without_library(tag: str) -> str:
    # `ollama list` drops the default namespace, so a declared library/x would never match its download.
    if tag.startswith("library/"):
        raise ValueError(f"should leave out the default namespace: {tag.removeprefix('library/')!r}")
    return tag


def group_name(name: str) -> str:
    if name == CHAT_BROKEN:
        raise ValueError("is the probes' own model group, which the lab always adds; pick another name")
    return name


class Price(Table):
    """Made-up dollars per token: local models cost $0, and budgets could never be hit otherwise."""

    input: Annotated[float, Field(ge=0)]
    output: Annotated[float, Field(ge=0)] = 0.0


class ModelGroup(Table):
    name: Annotated[
        str,
        matching(GROUP_NAME, "up to 63 lowercase letters, digits, dots and inner hyphens"),
        AfterValidator(group_name),
    ]
    ollama: Annotated[
        str, matching(OLLAMA_TAG, "an Ollama model tag such as qwen2.5:1.5b"), AfterValidator(without_library)
    ]
    kind: Literal["chat", "embed"]
    price: Price | None = None


UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}


def at_least_request(limit: str) -> str:
    # Ollama's values request 1Gi, and Kubernetes refuses a limit below the request.
    if int(limit[:-2]) * UNITS[limit[-2:]] < UNITS["Gi"]:
        raise ValueError("must be at least 1Gi, Ollama's memory request")
    return limit


class Ollama(Table):
    # The model's weights plus a KV cache per parallel request: qwen2.5:1.5b fits in the default.
    memory_limit: Annotated[
        str, matching(MEMORY, "a memory quantity such as 2560Mi or 4Gi"), AfterValidator(at_least_request)
    ] = "2560Mi"


DEFAULT_MODELS = (
    ModelGroup(name="chat-small", ollama="qwen2.5:1.5b", kind="chat", price=Price(input=0.0001, output=0.0002)),
    ModelGroup(name="embed", ollama="nomic-embed-text", kind="embed"),
)


# Team aliases and member names end up in .env variable names, so no dots.
TEAM_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
TeamName = Annotated[str, matching(TEAM_NAME, "up to 63 lowercase letters, digits and inner hyphens")]
RpmLimit = Annotated[int | None, Field(gt=0)]
Budget = Annotated[float | None, Field(ge=0)]  # made-up dollars, priced by the model groups


def not_a_probe_team(alias: str) -> str:
    if alias in PROBE_TEAMS:
        raise ValueError("is a probe team, which the lab always creates with the limits the probes need")
    return alias


def some_models[T: tuple[str, ...] | None](models: T) -> T:
    if models is not None and not models:
        raise ValueError("must name at least one model group")
    return models


class Member(Table):
    """A person in a team, with a key of their own drawing on the team's limits and budget."""

    name: TeamName
    # None: the team's model groups.
    models: Annotated[tuple[str, ...] | None, Field(strict=False), AfterValidator(some_models)] = None
    rpm_limit: RpmLimit = None
    max_budget: Budget = None


class Team(Table):
    alias: Annotated[TeamName, AfterValidator(not_a_probe_team)]
    models: Annotated[tuple[str, ...], Field(strict=False), AfterValidator(some_models)]
    rpm_limit: RpmLimit = None  # shared by the team key and its members' keys
    max_budget: Budget = None
    members: Annotated[tuple[Member, ...], Field(strict=False)] = ()

    @model_validator(mode="after")
    def members_within_team(self) -> Self:
        names = [member.name for member in self.members]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"members: each name must be unique, but {', '.join(repeated)} repeats")
        for i, member in enumerate(self.members):
            # The gateway would refuse these requests anyway, but only once they're made.
            outside = sorted(set(member.models or ()) - set(self.models))
            if outside:
                raise ValueError(f"members[{i}].models: {', '.join(outside)} isn't in the team's models")
            for limit in ("rpm_limit", "max_budget"):
                own, team = getattr(member, limit), getattr(self, limit)
                if own is not None and team is not None and own > team:
                    raise ValueError(f"members[{i}].{limit}: {own:g} is more than the team's {team:g}")
        return self


class Settings(Table):
    """Every table of the file: a new one is added here, and nowhere else."""

    access: Access = Access()
    # TOML arrays arrive as lists; the tuple keeps the frozen config immutable, and items stay strict.
    models: Annotated[tuple[ModelGroup, ...], Field(strict=False)] = DEFAULT_MODELS
    ollama: Ollama = Ollama()
    teams: Annotated[tuple[Team, ...], Field(strict=False)] = ()

    @model_validator(mode="after")
    def usable_models(self) -> Self:
        names = [group.name for group in self.models]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"models: each name must be unique, but {', '.join(repeated)} repeats")
        kinds = {group.kind for group in self.models}
        if kinds != {"chat", "embed"}:
            raise ValueError('models: needs at least one kind = "chat" and one kind = "embed" model group')
        return self

    @model_validator(mode="after")
    def usable_teams(self) -> Self:
        declared = {group.name for group in self.models}
        # Every key's .env variable, against what holds it, so two can't overwrite each other.
        holders = {key_var(alias): f"probe team {alias}" for alias in PROBE_TEAMS}
        holders[SCRAPE_KEY_ENV] = "the Prometheus scrape key"
        aliases = [team.alias for team in self.teams]
        repeated = sorted({alias for alias in aliases if aliases.count(alias) > 1})
        if repeated:
            raise ValueError(f"teams: each alias must be unique, but {', '.join(repeated)} repeats")
        for i, team in enumerate(self.teams):
            unknown = sorted(set(team.models) - declared)
            if unknown:
                raise ValueError(
                    f"teams[{i}].models: {', '.join(unknown)} isn't a declared model group "
                    f"(declared: {', '.join(sorted(declared))})"
                )
            keys = [(key_var(team.alias), f"teams[{i}]")]
            keys += [(key_var(team.alias, m.name), f"teams[{i}].members[{j}]") for j, m in enumerate(team.members)]
            for var, holder in keys:
                if var in holders:
                    raise ValueError(f"{holder}: its key would be saved as {var}, like {holders[var]}'s; rename one")
                holders[var] = holder
        return self

    def first(self, kind: Literal["chat", "embed"]) -> ModelGroup:
        return next(group for group in self.models if group.kind == kind)

    @property
    def default_chat(self) -> str:
        """The model group probes, `chat` and the eval judge use unless told otherwise."""
        return self.first("chat").name

    @property
    def chat_groups(self) -> list[str]:
        """The chat model groups, in the file's order."""
        return [group.name for group in self.models if group.kind == "chat"]

    @property
    def default_embed(self) -> str:
        return self.first("embed").name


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


# Which setup step applies a key once it changes, for `config show`; the longest matching prefix wins.
# "a new cluster" is `teardown --cluster`, then `setup cluster`: minikube publishes ports only when it creates one.
APPLIED_BY = {
    # Back to local, the cluster keeps publishing its ports until a new one replaces it.
    "access.exposure": "to network: a new cluster, then setup all; to local: setup all",
    "access.domain": "setup all (ingress, langfuse, litellm), then ui or config export",
    "access.ports.langfuse": "setup langfuse, then ui",
    "access.ports.https": "a new cluster, then setup all",
    "access.ports.kubernetes": "a new cluster, then config export",
    "access.ports": "ui",
    # The probe teams' models follow the default model groups, so their keys change too.
    "models": "setup ollama, setup litellm, then setup teams",
    "ollama": "setup ollama",
    "teams": "setup teams",
}


def applied_by(key: str) -> str:
    prefix = max((p for p in APPLIED_BY if key == p or key.startswith((f"{p}.", f"{p}["))), key=len, default=None)
    if prefix is None:
        raise LookupError(f"no setup step for {key}; add it to APPLIED_BY")
    return APPLIED_BY[prefix]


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
        raise problem(path, error, Document) from None
    set_in_file = keys_set(document) - {"version"}
    return LabConfig(**settings_of(document), path=path, set_in_file=frozenset(set_in_file))


def write_starter(home: Path) -> Path:
    """A commented bonsai.toml with every default, for the user to edit; never over an existing one."""
    path = home / FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(STARTER)
    return path


def upgrade(path: Path, document: dict[str, Any]) -> dict[str, Any]:
    """The document in the current schema version, with a notice when the file is older."""
    current, read_as = upgraded(path, document, VERSION, UPGRADES)
    if read_as < VERSION:
        # On stderr: `config show --format toml > bonsai.toml` is how the file gets upgraded.
        report.err_console.print(
            f"{path} uses schema version {read_as}; read as version {VERSION}. "
            "`llm-bonsai config show --format toml` prints it in the current version.",
            style="dim",
            soft_wrap=True,
        )
    return current


def keys_set(table: BaseModel, prefix: str = "") -> set[str]:
    """The dotted keys the file spelled out, as opposed to the ones left to their defaults."""
    found: set[str] = set()
    for name in table.model_fields_set:
        value = getattr(table, name)
        found |= keys_set(value, f"{prefix}{name}.") if isinstance(value, BaseModel) else {f"{prefix}{name}"}
    return found


def document(config: LabConfig) -> dict[str, Any]:
    """The effective config as a current-version document, defaults included."""
    found = Document(version=VERSION, **settings_of(config)).model_dump(exclude_none=True)  # TOML has no null
    if not found["teams"]:
        del found["teams"]  # tomli-w would write `teams = []` above everything else
    return found


def settings(config: LabConfig) -> list[tuple[str, str, bool]]:
    """Every setting as (dotted key, value, set in the file), for `config show`."""
    rows: list[tuple[str, str, bool]] = []

    def walk(prefix: str, table: Mapping[str, object]) -> None:
        for key, value in table.items():
            if isinstance(value, Mapping):
                walk(f"{prefix}{key}.", cast(Mapping[str, object], value))
            else:
                rows.append((f"{prefix}{key}", str(value), f"{prefix}{key}" in config.set_in_file))

    dumped = document(config)
    for name in Settings.model_fields:
        value = dumped.get(name)
        if name == "models":  # an array of tables: one row per model group, set together or not at all
            rows += [
                (f"models[{i}]", describe(group), "models" in config.set_in_file)
                for i, group in enumerate(config.models)
            ]
        elif name == "teams":
            set_in_file = "teams" in config.set_in_file
            rows += [(f"teams[{i}]", describe_team(team), set_in_file) for i, team in enumerate(config.teams)]
            if not config.teams:
                rows.append(("teams", f"none besides the probe teams, {' and '.join(PROBE_TEAMS)}", set_in_file))
        elif isinstance(value, Mapping):
            walk(f"{name}.", cast(Mapping[str, object], value))
    return rows


def describe(group: ModelGroup) -> str:
    price = f", ${group.price.input:g}/${group.price.output:g} per token in/out" if group.price else ""
    return f"{group.name}: {group.kind}, Ollama {group.ollama}{price}"


def limits(rpm_limit: int | None, max_budget: float | None, none: str = "no limits") -> str:
    """For people: 60 requests/min, $10 budget."""
    found = [
        f"{rpm_limit} requests/min" if rpm_limit is not None else "",
        f"${max_budget:g} budget" if max_budget is not None else "",
    ]
    return ", ".join(part for part in found if part) or none


def describe_team(team: Team) -> str:
    described = f"{team.alias}: {', '.join(team.models)}; {limits(team.rpm_limit, team.max_budget)}"
    members = [describe_member(member) for member in team.members]
    return f"{described}; members {', '.join(members)}" if members else described


def describe_member(member: Member) -> str:
    own = [", ".join(member.models)] if member.models else []
    if member.rpm_limit is not None or member.max_budget is not None:
        own.append(limits(member.rpm_limit, member.max_budget))
    return f"{member.name} ({'; '.join(own)})" if own else member.name


STARTER = f"""\
# The lab config for llm-bonsai. Every key is optional: a missing one keeps the default shown here.
# `llm-bonsai config show` prints the effective config and which setup step applies each change.
version = {VERSION}

[access]
# "local": the web pages are forwarded to this machine's loopback by `llm-bonsai ui`, and nothing
# listens on the network. "network": an ingress serves them over HTTPS to other machines, on
# langfuse.<domain>, gateway.<domain> and prometheus.<domain>; see docs/configuration.md first.
exposure = "local"
# The host name the lab's web pages are reached on. With local exposure the name must resolve to
# loopback: localhost, or a name you map to 127.0.0.1 in /etc/hosts (browsers resolve *.localhost to
# loopback by themselves). With network exposure, it and its subdomains must resolve to the lab host.
domain = "localhost"

[access.ports]
# The local ports `llm-bonsai ui` serves each page on. Langfuse only accepts logins on the exact
# URL it was installed with, so after changing its port or the domain run `llm-bonsai setup langfuse`.
langfuse = 3000
gateway = 4000
prometheus = 9090
# With network exposure, the ports the lab host publishes: every page over HTTPS, and the Kubernetes
# API that `config export` points other machines at. Published when the cluster is created.
https = 8443
kubernetes = 16443

# The model groups the gateway offers, all served by Ollama. The list replaces the defaults below as a
# whole, and needs at least one "chat" and one "embed" group: the first of each is the default that
# probes, `chat` and the eval judge use. The probes also get chat-broken, which falls back to the
# default chat group. After a change: `setup ollama`, `setup litellm`, then `setup teams`.
[[models]]
name = "chat-small"
ollama = "qwen2.5:1.5b"           # any tag from https://ollama.com/library
kind = "chat"
# Made-up dollars per token: local models cost nothing, and budgets could never run out otherwise.
price = {{ input = 0.0001, output = 0.0002 }}

[[models]]
name = "embed"
ollama = "nomic-embed-text"
kind = "embed"

[ollama]
# Enough for every model the lab keeps loaded, plus a KV cache per parallel request. Raise it with a
# bigger model, and keep the cluster's 14 GiB in mind: see docs/memory.md.
memory_limit = "2560Mi"

# Teams of your own, next to the probe teams (payments-ai and support-bot), which always exist. Each
# team gets a team key, saved to .env as LITELLM_KEY_<ALIAS>, and each member a key of their own,
# LITELLM_KEY_<ALIAS>_<NAME>. The team's limits are shared by all its keys; a member's, all optional,
# narrow theirs further. After a change: `setup teams` (with --prune to delete teams and members you
# removed). For example:
#
# [[teams]]
# alias = "search"
# models = ["chat-small", "embed"]  # declared model groups
# rpm_limit = 60                    # requests per minute, for the whole team
# max_budget = 10.0                 # made-up dollars, priced by the model groups
#
# [[teams.members]]
# name = "alice"
# models = ["chat-small"]           # a subset of the team's; all of them when left out
# rpm_limit = 20
"""
