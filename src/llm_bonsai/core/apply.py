"""`apply`: rerun only the setup steps whose inputs changed since they were last applied (docs/adr/0003).

The inputs come from the lab config, and from what the lab host publishes (the domain): the same values the
steps install. Each step records them in the cluster when it succeeds (core/install/applied.py), whichever
machine ran it.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from llm_bonsai.catalog import GATEWAY_NAMESPACE, GATEWAY_POD_LABELS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import ingress_inputs, langfuse_values, litellm_values, ollama_values
from llm_bonsai.core.teams import planned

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
        "ollama": ollama_values(config),
        "langfuse": langfuse_values(access),
        "litellm": litellm_values(config),
        "ingress": ingress_inputs(access),
        "teams": teams_inputs(config),
    }
    return {step: applied.canonical(inputs[step]) for step in STEPS}


def teams_inputs(config: LabConfig) -> list[object]:
    return [team.model_dump(mode="json") for team in planned(config)]


@dataclass(frozen=True)
class Change:
    step: str
    recorded: bool  # False: the step has no record yet, from a lab set up before records were kept

    def describe(self) -> str:
        why = STEPS[self.step] if self.recorded else f"{STEPS[self.step]}; no record of an earlier run"
        return f"{self.step} ({why})"


def plan(wanted: Mapping[str, str], recorded: Mapping[str, str]) -> list[Change]:
    """The steps to rerun, in order: those whose inputs differ from what they last applied."""
    return [Change(step, step in recorded) for step in STEPS if wanted[step] != recorded.get(step)]


def lab_installed(kube: Kube) -> bool:
    """Whether the gateway runs: without it, there's a lab to set up, not one to bring up to date."""
    return bool(kube.kubectl("get", "pods", "-l", GATEWAY_POD_LABELS, "-o", "name", namespace=GATEWAY_NAMESPACE))


def record_teams(kube: Kube, config: LabConfig) -> None:
    """After `setup teams` (or the teams step of `setup all` or `apply`) made the gateway match the lab config."""
    applied.record(kube, "teams", teams_inputs(config))
