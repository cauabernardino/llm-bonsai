"""`apply`: run the steps whose inputs changed since they were last applied, or were never applied (docs/adr/0003).

The inputs come from the lab config, from what the lab host publishes (the domain), from the platform's credentials
and from what this llm-bonsai ships (its manifests and pinned charts): the same values the steps install. Each step
records them in the cluster when it succeeds (core/install/applied.py), whichever machine ran it. A new cluster has no
records, so `apply` installs everything; an upgraded llm-bonsai reruns the steps whose files under infra/ or pinned
charts changed. What a step builds in Python (the ingress's objects, the components' Secrets) isn't hashed.
"""

import socket
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config import lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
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
    "ollama": "the models to pull, and Ollama's memory",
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


def wanted(config: LabConfig, publish: Publish | None, credentials: Credentials) -> dict[str, str | None]:
    """What each step would apply now, as `applied` records it; None for a step the lab config turns off."""
    access = Access(config.ports, publish)
    inputs: dict[str, object] = {
        "namespaces": manifest_inputs(*NAMESPACES),
        "secrets": secrets_inputs(credentials),
        "ollama": release_inputs(OLLAMA, ollama_values(config)),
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
            found.append(Change(step, had is not None, removes=want is None, forced=force and want == had))
    return found


def changes(
    kube: Kube,
    credentials: Credentials,
    config: LabConfig,
    publish: Publish | None,
    only: Collection[str] = (),
    force: bool = False,
) -> list[Change]:
    """The steps to run on the platform now."""
    return plan(wanted(config, publish, credentials), applied.recorded(kube), only, force)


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
