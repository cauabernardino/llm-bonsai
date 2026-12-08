"""`apply`: run the steps whose inputs changed since they were last applied, or were never applied (docs/adr/0003).

The inputs come from the lab config, from what the lab host publishes (the domain), from the platform's credentials
and from what this llm-bonsai ships (its manifests and pinned charts): the same values the steps install. Each step
records them in the cluster when it succeeds (core/install/applied.py), whichever machine ran it. A new cluster has no
records, so `apply` installs everything; an upgraded llm-bonsai reruns the steps whose files under infra/ or pinned
charts changed. What a step builds in Python (the ingress's objects, the components' Secrets) isn't hashed.
"""

import json
import re
import socket
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config import lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Gpus, Publish
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core import workstations
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import (
    CERT_MANAGER,
    CLICKHOUSE_OPERATOR,
    LANGFUSE,
    NAMESPACES,
    OLLAMA,
    POSTGRES,
    PROMETHEUS,
    VALKEY,
    ingress_inputs,
    langfuse_values,
    litellm_inputs,
    manifest_inputs,
    ollama_values,
    release_inputs,
    secrets_inputs,
)
from llm_bonsai.core.teams import planned
from llm_bonsai.errors import LabError

# Every step, in the order `apply` runs them, and what each one applies. Langfuse goes before LiteLLM so the gateway's
# first requests are traced; the teams and Prometheus need the gateway running.
STEPS: dict[str, str] = {
    "namespaces": "the namespaces and their network policies",
    "secrets": "the components' Secrets, from the platform's credentials",
    "ollama": "the models to pull, Ollama's memory, and the GPU",
    "postgres": "the gateway's Postgres",
    "valkey": "Valkey, the gateway's cache and rate-limit store",
    "cert-manager": "cert-manager, for the ClickHouse operator",
    "clickhouse-operator": "the ClickHouse operator, for Langfuse",
    "langfuse": "the URL its login works on",
    "litellm": "the model groups",
    "ingress": "the domain and port the lab host publishes",
    "teams": "the teams and members, their models and limits",
    "prometheus": "Prometheus, on while [prometheus] enabled is true",
}


def wanted(config: LabConfig, publish: Publish | None, gpus: Gpus, credentials: Credentials) -> dict[str, str | None]:
    """What each step would apply now, as `applied` records it; None for a step the lab config turns off."""
    access = Access(config.ports, publish)
    inputs: dict[str, object] = {
        "namespaces": manifest_inputs(*NAMESPACES),
        "secrets": secrets_inputs(credentials),
        "ollama": release_inputs(OLLAMA, ollama_values(config, gpus)),
        "postgres": manifest_inputs(POSTGRES),
        "valkey": manifest_inputs(VALKEY),
        "cert-manager": release_inputs(CERT_MANAGER, {}),
        "clickhouse-operator": release_inputs(CLICKHOUSE_OPERATOR, {}),
        "langfuse": release_inputs(LANGFUSE, langfuse_values(access)),
        "litellm": litellm_inputs(config, credentials),
        "ingress": ingress_inputs(access),
        "teams": teams_inputs(config),
        "prometheus": manifest_inputs(PROMETHEUS) if config.prometheus.enabled else None,
    }
    return {step: None if inputs[step] is None else applied.canonical(inputs[step]) for step in STEPS}


def teams_inputs(config: LabConfig) -> list[object]:
    return [team.model_dump(mode="json") for team in planned(config)]


@dataclass(frozen=True)
class Change:
    step: str
    recorded: bool  # whether the step has run on this platform before
    removes: bool = False  # the lab config turned the step off: it takes away what it installed
    forced: bool = False  # rerun on request (--force), changed or not
    differences: tuple[str, ...] = ()  # what changed since it last ran, one `where: old → new` each

    def describe(self) -> str:
        if self.removes:
            return f"{self.step} (turned off in the lab config: removes it)"
        why = "rerun on request" if self.forced else None if self.recorded else "not applied yet"
        return f"{self.step} ({STEPS[self.step]}{f'; {why}' if why else ''})"


def plan(
    wanted: Mapping[str, str | None], recorded: Mapping[str, str], only: Collection[str] = (), force: bool = False
) -> list[Change]:
    """The steps to run, in order: those whose inputs differ from what they last applied, or all of them with
    `force`; within `only` when it names any. A step that's off and has no record never ran, or ran before
    records were kept, and is left as it is."""
    unknown = sorted(set(only) - set(STEPS))
    if unknown:
        raise LabError(f"no step {', '.join(unknown)}; the steps are {', '.join(STEPS)}")
    found: list[Change] = []
    for step in STEPS:
        if only and step not in only:
            continue
        want, had = wanted[step], recorded.get(step)
        if want is None and had is None:
            continue
        if force or want != had:
            changed = differences(decoded(had), decoded(want)) if had and want else []
            found.append(
                Change(step, had is not None, want is None, forced=force and want == had, differences=tuple(changed))
            )
    return found


def decoded(record: str) -> object:
    """A step's record; one that isn't JSON, edited by hand, shows whole rather than stopping `apply`."""
    try:
        return json.loads(record)
    except ValueError:
        return record


# Inputs recorded by checksum: a change says so, never what they hold.
BY_CHECKSUM = frozenset({"credentials", "provider_keys"})
FILE_HASH = re.compile(r"[0-9a-f]{16}")  # content_hash: a file under infra/ this llm-bonsai ships


def differences(before: object, after: object, where: str = "") -> list[str]:
    """What differs between two records of one step, as `where: old → new`: down to the values the lab config sets,
    such as `overlay.ollama.models.pull`, with list entries named by their name or alias when they have one."""
    old, new = as_fields(before), as_fields(after)
    if old is not None and new is not None:
        found: list[str] = []
        for key in [*old, *(key for key in new if key not in old)]:
            inner = f"{where}{key}" if key.startswith("[") or not where else f"{where}.{key}"
            found += differences(old.get(key, MISSING), new.get(key, MISSING), inner)
        return found
    named_before, named_after = by_name(before), by_name(after)
    if named_before is not None and named_after is not None:
        return differences(named_before, named_after, where)
    if before == after:
        return []
    if where.rsplit(".", 1)[-1] in BY_CHECKSUM:
        return [f"{where}: changed"]
    if (
        isinstance(before, str)
        and isinstance(after, str)
        and FILE_HASH.fullmatch(before)
        and FILE_HASH.fullmatch(after)
    ):
        return [f"{where}: changed in this llm-bonsai"]
    return [f"{where or 'the record'}: {shown(before)} → {shown(after)}"]


MISSING = object()


def as_fields(value: object) -> dict[str, object] | None:
    return cast(dict[str, object], value) if isinstance(value, dict) else None


def by_name(value: object) -> dict[str, object] | None:
    """A list of records keyed by what names each, such as a model group's model_name; None for anything else, or
    when one has no name or two share one, so the list compares whole."""
    entries = cast(list[object], value) if isinstance(value, list) else None
    if entries is None:
        return None
    names: list[str] = []
    for entry in entries:
        fields = as_fields(entry) or {}
        name = next((fields[key] for key in ("model_name", "alias", "name") if key in fields), None)
        if not isinstance(name, str):
            return None
        names.append(f"[{name}]")
    return dict(zip(names, entries, strict=True)) if len(set(names)) == len(names) else None


def shown(value: object) -> str:
    if value is MISSING:
        return "(none)"
    text = json.dumps(value)
    return text if len(text) <= 80 else text[:77] + "…"


def changes(
    kube: Kube,
    credentials: Credentials,
    config: LabConfig,
    publish: Publish | None,
    gpus: Gpus,
    only: Collection[str] = (),
    force: bool = False,
) -> list[Change]:
    """The steps to run on the platform now."""
    return plan(wanted(config, publish, gpus, credentials), applied.recorded(kube), only, force)


def record_teams(kube: Kube, config: LabConfig, matches: bool) -> None:
    """After the teams step: recorded only when the gateway has nothing beyond the lab config's teams, so a team
    removed from the file keeps `apply` from saying it's up to date until `apply --prune` removes it."""
    if matches:
        applied.record(kube, "teams", teams_inputs(config))
    else:
        applied.forget(kube, "teams")


def this_machine(kube: Kube) -> str:
    """Who applies from here, as the shared lab config names it: the lab host, a workstation by its name, or
    a machine on an older exported admin kubeconfig by its host name."""
    if kube.location.on_lab_host:
        return "the lab host"
    return workstations.this_workstation(kube) or f"{socket.gethostname()} (admin kubeconfig)"


def shared_config(text: str) -> LabConfig | None:
    """The shared lab config, read; None when this llm-bonsai can't read it (written by a newer one)."""
    try:
        return lab_config.parse(text, Path(f"{applied.NAMESPACE}/{applied.CONFIG_CONFIGMAP}"), notice=False)
    except LabError:
        return None


def same_config(config: LabConfig, shared: applied.SharedConfig) -> bool:
    """Whether a lab config means what the shared one does: comments and layout aside. One this llm-bonsai
    can't read differs."""
    theirs = shared_config(shared.text)
    return theirs is not None and lab_config.document(config) == lab_config.document(theirs)


def share(kube: Kube, config: LabConfig) -> None:
    """After a step applied `config`: it becomes the lab config every workstation compares its own with. Its
    text as read when the command started, so an edit made while a step ran isn't shared as applied."""
    applied.share_config(kube, config.text, this_machine(kube))
