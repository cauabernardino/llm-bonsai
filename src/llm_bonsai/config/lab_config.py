"""The lab config: `bonsai.toml` in the lab home, written by hand (`config init` starts one) and read by the CLI.

Without the file, the built-in defaults apply, and they are what every probe is written against.
Reading is strict: an unknown key or a wrong type is an error naming the file and the key, so a
typo can't fall back to a default unnoticed.

Every file states its schema `version`. A file from an older llm-bonsai is upgraded in memory one
version at a time (UPGRADES), and one from a newer llm-bonsai is refused.
"""

import re
import tomllib
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self, cast, get_args

from pydantic import AfterValidator, Field, ValidationError, model_validator

from llm_bonsai import report
from llm_bonsai.catalog import CHAT_BROKEN, PROBE_TEAMS, SCRAPE_KEY_ENV, key_var
from llm_bonsai.config.toml_file import Port, Table, Upgrades, keys_set, matching, problem, upgraded
from llm_bonsai.errors import LabError

FILE_NAME = "bonsai.toml"
VERSION = 1
UPGRADES: Upgrades = {}  # empty until the schema first changes

PageName = Literal["langfuse", "gateway", "prometheus"]
PAGES: tuple[PageName, ...] = get_args(PageName)


class Ports(Table):
    """The local ports `llm-bonsai ui` forwards each page to, with local exposure."""

    langfuse: Port = 3000
    gateway: Port = 4000
    prometheus: Port = 9090

    @model_validator(mode="after")
    def different(self) -> Self:
        if len(set(self.model_dump().values())) < len(type(self).model_fields):
            raise ValueError(f"must all be different, not {self.model_dump()}")
        return self


# A model group name clients ask for, and an Ollama model tag such as qwen2.5:1.5b-instruct-q4_K_M
# or hf.co/user/repo:Q4_K_M.
GROUP_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,61}[a-z0-9])?")
OLLAMA_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*(:[A-Za-z0-9._-]+)?")
# A provider group: LiteLLM's name for the provider (openai, anthropic, mistral, …), the provider's own model name,
# and the credential holding its key, which names it as a key so it can't take a name the platform uses.
PROVIDER = re.compile(r"[a-z][a-z0-9_]*")
PROVIDER_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
PROVIDER_KEY = re.compile(r"[A-Z][A-Z0-9_]*_API_KEY")
# A Kubernetes memory quantity in binary units, the ones the platform's limits use.
MEMORY = re.compile(r"[1-9][0-9]*(Ki|Mi|Gi)")


def without_library(tag: str | None) -> str | None:
    # `ollama list` drops the default namespace, so a declared library/x would never match its download.
    if tag is not None and tag.startswith("library/"):
        raise ValueError(f"should leave out the default namespace: {tag.removeprefix('library/')!r}")
    return tag


def group_name(name: str) -> str:
    if name == CHAT_BROKEN:
        raise ValueError("is the probes' own model group, which the platform always adds; pick another name")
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
    kind: Literal["chat", "embed"]
    # Served by the platform's Ollama...
    ollama: Annotated[
        str | None, matching(OLLAMA_TAG, "an Ollama model tag such as qwen2.5:1.5b"), AfterValidator(without_library)
    ] = None
    price: Price | None = None
    # ...or by a provider, over the internet, with your key.
    provider: Annotated[str | None, matching(PROVIDER, "LiteLLM's name for a provider, such as openai")] = None
    model: Annotated[str | None, matching(PROVIDER_MODEL, "the provider's name for a model")] = None
    key: Annotated[str | None, matching(PROVIDER_KEY, "a credential's name ending in _API_KEY")] = None

    @property
    def local(self) -> bool:
        """Served by the platform's Ollama, at no cost; otherwise by a provider, which charges for it."""
        return self.ollama is not None

    @model_validator(mode="after")
    def one_server(self) -> Self:
        by_provider = (self.provider, self.model, self.key)
        if self.ollama is not None:
            if any(by_provider):
                raise ValueError("takes either ollama, or provider, model and key, not both")
        elif not all(by_provider):
            raise ValueError("needs ollama, or provider, model and key")
        elif self.price is not None:
            raise ValueError("price: only for Ollama groups; LiteLLM prices a provider's models itself")
        return self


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
    # Unset, Ollama's own defaults apply (docs/memory.md): 3 models at once, a 4096-token context on a CPU, f16.
    max_loaded_models: Annotated[int, Field(ge=1)] | None = None  # OLLAMA_MAX_LOADED_MODELS
    context_length: Annotated[int, Field(ge=512)] | None = None  # OLLAMA_CONTEXT_LENGTH
    kv_cache_type: Literal["f16", "q8_0", "q4_0"] | None = None  # OLLAMA_KV_CACHE_TYPE


class Prometheus(Table):
    enabled: bool = False


DEFAULT_MODELS = (
    ModelGroup(name="chat-small", ollama="qwen2.5:1.5b", kind="chat", price=Price(input=0.0001, output=0.0002)),
    ModelGroup(name="embed", ollama="nomic-embed-text", kind="embed"),
)


# Team aliases and member names end up in credential names, so no dots.
TEAM_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
TeamName = Annotated[str, matching(TEAM_NAME, "up to 63 lowercase letters, digits and inner hyphens")]
RpmLimit = Annotated[int | None, Field(gt=0)]
Budget = Annotated[float | None, Field(ge=0)]  # made-up dollars, priced by the model groups


def not_a_probe_team(alias: str) -> str:
    if alias in PROBE_TEAMS:
        raise ValueError("is a probe team, which the platform always creates with the limits the probes need")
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

    ports: Ports = Ports()
    # TOML arrays arrive as lists; the tuple keeps the frozen config immutable, and items stay strict.
    models: Annotated[tuple[ModelGroup, ...], Field(strict=False)] = DEFAULT_MODELS
    ollama: Ollama = Ollama()
    teams: Annotated[tuple[Team, ...], Field(strict=False)] = ()
    prometheus: Prometheus = Prometheus()

    @model_validator(mode="after")
    def usable_models(self) -> Self:
        names = [group.name for group in self.models]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(f"models: each name must be unique, but {', '.join(repeated)} repeats")
        served_locally = {group.kind for group in self.models if group.local}
        if served_locally != {"chat", "embed"}:
            raise ValueError(
                'models: needs at least one kind = "chat" and one kind = "embed" model group served by Ollama, '
                "the defaults the probes use"
            )
        return self

    @model_validator(mode="after")
    def usable_teams(self) -> Self:
        declared = {group.name for group in self.models}
        # Every key's credential name, against what holds it, so two can't overwrite each other.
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
        """The default group of a kind: the first one Ollama serves. A provider's group costs real money,
        so it's used only where it's named: a suite's target, `probe load --model`, a team's models."""
        return next(group for group in self.models if group.kind == kind and group.local)

    @property
    def default_chat(self) -> str:
        """The model group probes, `chat` and the eval judge use unless told otherwise."""
        return self.first("chat").name

    @property
    def chat_groups(self) -> list[str]:
        """The chat model groups, in the file's order."""
        return [group.name for group in self.models if group.kind == "chat"]

    @property
    def local_chat_groups(self) -> list[str]:
        """The chat model groups Ollama serves, in the file's order: the ones that cost nothing."""
        return [group.name for group in self.models if group.kind == "chat" and group.local]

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
    text: str = ""  # the file as it was read, comments and all: what gets shared once it's applied


def settings_of(model: Settings) -> dict[str, Any]:
    """The tables of a Document or LabConfig, as validated models."""
    return {name: getattr(model, name) for name in Settings.model_fields}


# What applies a key once it changes, for `config show`; the longest matching prefix wins. `apply` runs the steps
# whose inputs a change touches.
APPLIED_BY = {
    "ports.langfuse": "apply, then ui",
    "ports": "ui",
    "models": "apply",
    "ollama": "apply",
    "teams": "apply (--prune deletes the ones you removed)",
    "prometheus": "apply",
}


def applied_by(key: str) -> str:
    prefix = max((p for p in APPLIED_BY if key == p or key.startswith((f"{p}.", f"{p}["))), key=len, default=None)
    if prefix is None:
        raise LookupError(f"nothing applies {key}; add it to APPLIED_BY")
    return APPLIED_BY[prefix]


def load(home: Path) -> LabConfig:
    """The lab config in `home`, or the defaults when there is no file."""
    path = home / FILE_NAME
    if not path.is_file():
        return LabConfig()
    return parse(path.read_text(), path)


def parse(text: str, path: Path, notice: bool = True) -> LabConfig:
    """A lab config's text, as strictly as a file: `path` names it in errors, and in the result. Empty text is
    the defaults, as a lab home without the file. `notice`: say when the file is in an older schema version."""
    if not text.strip():
        return LabConfig()
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise LabError(f"{path}: {error}") from error
    try:
        document = Document.model_validate(upgrade(path, raw, notice))
    except ValidationError as error:
        raise problem(path, error, Document) from None
    set_in_file = keys_set(document) - {"version"}
    return LabConfig(**settings_of(document), path=path, set_in_file=frozenset(set_in_file), text=text)


def write_starter(home: Path, user: str) -> Path:
    """A commented bonsai.toml with every default and a `lab` team with `user` in it, for the user to edit;
    never over an existing one."""
    path = home / FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(starter(user))
    return path


def starter(user: str) -> str:
    return STARTER.replace("{user}", member_name(user))


def member_name(user: str) -> str:
    """A login name as a member's name: lowercase letters, digits and inner hyphens; `me` if nothing is left."""
    plain = unicodedata.normalize("NFKD", user).encode("ascii", "ignore").decode()  # José → Jose
    name = re.sub(r"[^a-z0-9-]+", "-", plain.lower()).strip("-")[:63].strip("-")
    return name if TEAM_NAME.fullmatch(name) else "me"


def upgrade(path: Path, document: dict[str, Any], notice: bool = True) -> dict[str, Any]:
    """The document in the current schema version, with a notice when the file is older."""
    current, read_as = upgraded(path, document, VERSION, UPGRADES)
    if notice and read_as < VERSION:
        # On stderr: `config show --format toml > bonsai.toml` is how the file gets upgraded.
        report.err_console.print(
            f"{path} uses schema version {read_as}; read as version {VERSION}. "
            "`llm-bonsai config show --format toml` prints it in the current version.",
            style="dim",
            soft_wrap=True,
        )
    return current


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
    if not group.local:
        return f"{group.name}: {group.kind}, {group.provider} {group.model}, key {group.key}, priced by LiteLLM"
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
# `llm-bonsai config show` prints the effective config. `llm-bonsai apply` applies a change.
version = {VERSION}

[ports]
# The local ports `llm-bonsai ui` serves each page on, at localhost. Langfuse only accepts logins on the
# exact URL it was installed with, so after changing its port run `llm-bonsai apply`. When the
# lab host publishes the platform to your network ([publish] in its host.toml), it serves the pages over
# HTTPS instead, and these aren't used.
langfuse = 3000
gateway = 4000
prometheus = 9090

# The model groups the gateway offers. The list replaces the defaults below as a whole, and needs at least
# one "chat" and one "embed" group served by Ollama: the first of each is the default that probes, `chat`
# and the eval judge use. The probes also get chat-broken, which falls back to the default chat group.
# Keep the lab team's models below in step with them.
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

# A provider's model, with your own key, costs real money: the probes never use it by default, only where
# it's named (a team's models, a suite's target, `probe load --model`). LiteLLM prices it from its own list.
# Save the key with `llm-bonsai credentials set OPENAI_API_KEY`, and give every team that may use it a
# max_budget. For example:
#
# [[models]]
# name = "chat-cloud"
# provider = "openai"               # LiteLLM's name for it: openai, anthropic, gemini, mistral, …
# model = "gpt-5-mini"              # the provider's name for the model
# key = "OPENAI_API_KEY"            # the credential holding its key
# kind = "chat"

[ollama]
# Enough for every model the platform keeps loaded, plus a KV cache per parallel request. Raise it with a
# bigger model, and keep the cluster's 14 GiB in mind: see docs/memory.md.
memory_limit = "2560Mi"
# Unset, these follow Ollama's defaults; docs/memory.md says what each costs.
# max_loaded_models = 3             # models held in memory at once
# context_length = 4096             # tokens per request, unless a request asks for another
# kv_cache_type = "q8_0"            # f16 (Ollama's), q8_0 (about half the KV cache) or q4_0

# Teams of your own, next to the probe teams (payments-ai and support-bot), which always exist. Each
# team gets a team key, saved to the platform's credentials as LITELLM_KEY_<ALIAS>, and each member a key of their own,
# LITELLM_KEY_<ALIAS>_<NAME>. The team's limits are shared by all its keys; a member's, all optional,
# narrow theirs further. Without [[teams]], there are none besides the probe teams. `apply --prune` deletes
# teams and members you removed.
#
# The platform's own team, with you in it: `chat --as lab/{{user}}` talks through your key. Add each model group
# you declare to its models, and give it a max_budget, in real dollars, once one of them is a provider's.
[[teams]]
alias = "lab"
models = ["chat-small"]           # declared model groups
# rpm_limit = 60                  # requests per minute, for the whole team
# max_budget = 5.00               # dollars, at the model groups' prices (made up for Ollama's)

[[teams.members]]
name = "{{user}}"
# models = ["chat-small"]         # a subset of the team's; all of them when left out

[prometheus]
# One Prometheus pod scraping the gateway's metrics. `apply` installs it, and removes it again once this
# is false; its metrics are kept in the pod only. One from before llm-bonsai 0.4 is adopted by true.
enabled = false
"""
