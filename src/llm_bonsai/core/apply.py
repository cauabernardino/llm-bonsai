"""`apply`: rerun only the setup steps whose inputs changed since they were last applied (docs/adr/0003).

The inputs come from the lab config, and from what the lab host publishes (the domain): the same values the
steps install. Each step records them in the cluster when it succeeds (core/install/applied.py), whichever
machine ran it.
"""

import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from llm_bonsai.catalog import GATEWAY_NAMESPACE, GATEWAY_POD_LABELS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config import lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core import workstations
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import (
    LANGFUSE,
    LITELLM,
    OLLAMA,
    ingress_inputs,
    langfuse_values,
    litellm_values,
    ollama_values,
    release_inputs,
)
from llm_bonsai.core.teams import planned
from llm_bonsai.errors import LabError

# The steps that follow the lab config, in the order `setup all` runs them; and what each one applies.
STEPS: dict[str, str] = {
    "ollama": "the models to pull, and Ollama's memory",
    "langfuse": "the URL its login works on",
    "litellm": "the model groups",
    "ingress": "the domain and port the lab host publishes",
    "teams": "the teams and members, their models and limits",
}


def wanted(config: LabConfig, publish: Publish | None) -> dict[str, str]:
    """What each step would apply now, from the lab config and what the lab host publishes, as `applied` records
    it."""
    access = Access(config.ports, publish)
    inputs: dict[str, object] = {
        "ollama": release_inputs(OLLAMA, ollama_values(config)),
        "langfuse": release_inputs(LANGFUSE, langfuse_values(access)),
        "litellm": release_inputs(LITELLM, litellm_values(config)),
        "ingress": ingress_inputs(access),
        "teams": teams_inputs(config),
    }
    return {step: applied.canonical(inputs[step]) for step in STEPS}


def teams_inputs(config: LabConfig) -> list[object]:
    return [team.model_dump(mode="json") for team in planned(config)]


@dataclass(frozen=True)
class Change:
    step: str
    recorded: bool  # False: the step has no record yet, from a platform set up before records were kept

    def describe(self) -> str:
        why = STEPS[self.step] if self.recorded else f"{STEPS[self.step]}; no record of an earlier run"
        return f"{self.step} ({why})"


def plan(wanted: Mapping[str, str], recorded: Mapping[str, str]) -> list[Change]:
    """The steps to rerun, in order: those whose inputs differ from what they last applied."""
    return [Change(step, step in recorded) for step in STEPS if wanted[step] != recorded.get(step)]


def changes(kube: Kube, config: LabConfig, publish: Publish | None) -> list[Change] | None:
    """The steps to rerun on the platform now; None when there's no platform to bring up to date (`setup all` first)."""
    if not lab_installed(kube):
        return None
    return plan(wanted(config, publish), applied.recorded(kube))


def lab_installed(kube: Kube) -> bool:
    """Whether the gateway runs: without it, there's a platform to set up, not one to bring up to date."""
    return bool(kube.kubectl("get", "pods", "-l", GATEWAY_POD_LABELS, "-o", "name", namespace=GATEWAY_NAMESPACE))


def record_teams(kube: Kube, config: LabConfig, matches: bool) -> None:
    """After `setup teams`, or the teams step of `setup all` or `apply`: recorded only when the gateway has
    nothing beyond the lab config's teams, so a team removed from the file keeps `apply` from saying it's
    up to date until `setup teams --prune` removes it."""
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
