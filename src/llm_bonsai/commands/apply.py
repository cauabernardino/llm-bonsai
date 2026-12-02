"""`llm-bonsai apply`: bring the platform up to date with its lab config, running only the steps a change needs."""

from collections.abc import Callable
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.commands.context import confirm_lab_config, installer_of, lab_of, on_lab_host
from llm_bonsai.commands.setup import recorded_access
from llm_bonsai.core import apply, teams
from llm_bonsai.core.install import applied
from llm_bonsai.errors import LabError


def command(
    ctx: typer.Context,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Say which steps would run, and run none.")] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", "-y", help="Apply this machine's lab config even if another machine applied a different one."
        ),
    ] = False,
) -> None:
    """Rerun only the setup steps whose part of the lab config changed since they last ran.

    Each step that follows the lab config (Ollama, Langfuse, LiteLLM, the ingress, the teams) records what it
    applied in the cluster, from whichever machine ran it; this compares that with bonsai.toml and what the lab
    host publishes now. A new llm-bonsai with another chart or values file counts as a change too. `setup all`
    remains the way to set a platform up, or repair one.
    """
    lab = lab_of(ctx)
    config, access = lab.config, recorded_access(lab)
    changes = apply.changes(lab.kube, config, access.publish)
    if changes is None:
        raise LabError("the platform isn't set up yet: `llm-bonsai setup all` installs it")
    if not changes:
        # Nothing runs, so nothing to ask: the shared copy changes only if it's this machine's to change.
        report.line(("✓ up to date: ", "bold green"), f"the platform{on_lab_host(lab)} runs its lab config as it is")
        shared = applied.shared_config(lab.kube)
        if not dry_run and (shared is None or shared.by == apply.this_machine(lab.kube)):
            apply.share(lab.kube, config)
        return
    if not dry_run:
        confirm_lab_config(lab, yes)
    report.line(("Steps to rerun", "bold"), f"{on_lab_host(lab)}:")
    for change in changes:
        report.line(("  • ", "bold"), change.describe())
    if dry_run:
        return
    installer = installer_of(ctx)
    rerun = {change.step for change in changes}

    def ensure_teams() -> None:
        if "litellm" in rerun:
            lab.gateway.after_redeploy()  # the gateway's pod was just replaced
        with lab.gateway.admin() as admin:
            matches = teams.ensure_teams(
                admin, lab.credentials, teams.planned(config), prune=False, confirm=lambda what: None
            )
        apply.record_teams(lab.kube, config, matches)
        teams.warn_without_budget(config)

    steps: dict[str, Callable[[], None]] = {
        "ollama": lambda: installer.install_ollama(config),
        "langfuse": lambda: installer.install_langfuse(access),
        "litellm": lambda: installer.install_litellm(config),
        "ingress": lambda: installer.install_ingress(access),
        "teams": ensure_teams,
    }
    for number, change in enumerate(changes, start=1):
        report.step(number, len(changes), change.step)
        steps[change.step]()
    apply.share(lab.kube, config)
    report.console.print()
    report.line(("✓ applied. ", "bold green"), "Next: `llm-bonsai probe smoke`.")
