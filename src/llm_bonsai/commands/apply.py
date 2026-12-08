"""`llm-bonsai apply`: install the platform, or bring it up to date with its lab config, running only the steps a
change needs."""

import time
from collections.abc import Callable, Sequence
from typing import Annotated

import httpx
import typer

from llm_bonsai import report
from llm_bonsai.catalog import GATEWAY
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import confirm_lab_config, installer_of, lab_of, on_lab_host
from llm_bonsai.config.access import Access
from llm_bonsai.core import apply, teams
from llm_bonsai.core.install import applied, prometheus
from llm_bonsai.core.pages import ingress_installed
from llm_bonsai.errors import LabError


def command(
    ctx: typer.Context,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Say which steps would run and what changed for each, and run none. Exits with 2 if a step would run.",
        ),
    ] = False,
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--only", metavar="STEP", help=f"Run only this step, if it changed (repeatable): {', '.join(apply.STEPS)}."
        ),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Run the steps whether they changed or not: every step, or the --only ones.")
    ] = False,
    set_values: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            metavar="KEY=VALUE",
            help="One-off Helm override for the gateway, with --only litellm, e.g. gateway.replicaCount=2. The next "
            "`apply` puts the gateway back.",
        ),
    ] = None,
    prune: Annotated[
        bool,
        typer.Option(
            "--prune", help="Delete the teams and members the gateway has but the lab config doesn't, with their keys."
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Apply this machine's lab config even if another machine applied a different one; with --prune, "
            "delete without asking, but still stop if another machine applied a different lab config.",
        ),
    ] = False,
) -> None:
    """Install the platform, or bring it up to date: run each step that's new or whose inputs changed.

    Every step records what it applied in the cluster, from whichever machine ran it: its part of bonsai.toml, what
    the lab host publishes and whether it has a GPU, the platform's credentials, and the charts and manifests this
    llm-bonsai ships. A new cluster has no records, so everything runs. `--only` and `--force` pick steps by hand.
    """
    run(ctx, dry_run=dry_run, only=only or (), force=force, set_values=set_values or (), prune=prune, yes=yes)


def run(
    ctx: typer.Context,
    *,
    dry_run: bool = False,
    only: Sequence[str] = (),
    force: bool = False,
    set_values: Sequence[str] = (),
    prune: bool = False,
    yes: bool = False,
) -> None:
    if set_values and list(only) != ["litellm"]:
        raise LabError("--set overrides the gateway's chart: use it with --only litellm")
    if prune and only and "teams" not in only:
        raise LabError("--prune deletes teams: use it without --only, or with --only teams")
    lab = lab_of(ctx)
    applied.refuse_if_newer_applied(lab.kube)
    config, access = lab.config, recorded_access(lab)
    gpus = lab.host_facts.cluster.gpus if lab.host_facts else "none"
    changes = apply.changes(
        lab.kube, lab.credentials, config, access.publish, gpus, only=only, force=force or bool(set_values)
    )
    if prune and "teams" not in {change.step for change in changes}:
        # A team made in the LiteLLM UI after the last run leaves the teams record as it was: look anyway.
        changes += apply.changes(lab.kube, lab.credentials, config, access.publish, gpus, only=["teams"], force=True)
    if not changes:
        # Nothing runs, so nothing to ask: the shared copy changes only if it's this machine's to change.
        picked = f" ({', '.join(only)})" if only else ""
        report.line(
            ("✓ up to date: ", "bold green"), f"the platform{on_lab_host(lab)} runs its lab config as it is{picked}"
        )
        warn_if_scaled(lab, gateway_reruns=False)
        shared = applied.shared_config(lab.kube)
        if not dry_run and not only and (shared is None or shared.by == apply.this_machine(lab.kube)):
            apply.share(lab.kube, config)
        return
    if not dry_run:
        confirm_lab_config(lab, yes and not prune)  # a stale lab config must never prune another machine's teams
    report.line(("Steps to run", "bold"), f"{on_lab_host(lab)}:")
    for change in changes:
        report.line(("  • ", "bold"), change.describe())
        shown = change.differences[:DIFFERENCES_SHOWN]
        for difference in shown:
            report.line("      ", (difference, "dim"))
        if len(change.differences) > len(shown):
            report.line("      ", (f"and {len(change.differences) - len(shown)} more", "dim"))
    warn_if_scaled(lab, gateway_reruns="litellm" in {change.step for change in changes})
    if dry_run:
        raise typer.Exit(code=2)  # like `terraform plan -detailed-exitcode`: something would change

    installer = installer_of(ctx)
    gateway_replaced = False

    def gateway_ready() -> None:
        """Before a step that talks to the gateway: a port-forward could land on the pod the litellm step replaced."""
        nonlocal gateway_replaced
        if gateway_replaced:
            lab.gateway.after_redeploy()
            gateway_replaced = False

    def install_litellm() -> None:
        nonlocal gateway_replaced
        installer.install_litellm(config, set_values)
        gateway_replaced = True

    def ensure_teams() -> None:
        def confirm(what: str) -> None:
            if not yes:
                typer.confirm(f"Delete {what}{on_lab_host(lab)}, with their keys?", abort=True)

        gateway_ready()
        with lab.gateway.admin() as admin:
            matches = teams.ensure_teams(admin, lab.credentials, teams.planned(config), prune, confirm)
        apply.record_teams(lab.kube, config, matches)
        teams.warn_without_budget(config)

    def ollama_step() -> None:
        installer.install_ollama(config, gpus)
        warm_up(lab, config.first("chat").ollama or "")

    def prometheus_step() -> None:
        if not config.prometheus.enabled:
            installer.remove_prometheus()
            return
        gateway_ready()
        with lab.gateway.admin() as admin:
            scrape_key = prometheus.ensure_scrape_key(admin, lab.credentials)
        installer.install_prometheus(scrape_key)
        report.line(("✓ Prometheus is up: ", "bold green"), lab.access.url("prometheus"))

    steps: dict[str, Callable[[], None]] = {
        "namespaces": installer.install_namespaces,
        "secrets": installer.install_secrets,
        "ollama": ollama_step,
        "postgres": installer.install_postgres,
        "valkey": installer.install_valkey,
        "cert-manager": installer.install_cert_manager,
        "clickhouse-operator": installer.install_clickhouse_operator,
        "langfuse": lambda: installer.install_langfuse(access),
        "litellm": install_litellm,
        "ingress": lambda: installer.install_ingress(access),
        "teams": ensure_teams,
        "prometheus": prometheus_step,
    }
    for number, change in enumerate(changes, start=1):
        report.step(number, len(changes), change.step)
        steps[change.step]()
    if not set_values:  # this lab config is applied (teams beyond it may remain): other machines compare theirs with it
        apply.share(lab.kube, config)
    report.console.print()
    report.line(("✓ applied. ", "bold green"), "Next: `llm-bonsai probe smoke`.")


DIFFERENCES_SHOWN = 8  # per step


def warm_up(lab: Lab, model: str) -> None:
    """Load the default chat model after Ollama restarted, so the first request doesn't wait for it. A failure is a
    warning: the platform is installed, and the first request loads the model anyway."""
    started = time.monotonic()
    try:
        lab.ollama.load(model)
    except (LabError, httpx.HTTPError) as error:
        report.warning(f"couldn't load {model} ahead of the first request: {error}")
        return
    report.line(("✓ ", "green"), f"{model} loaded in {time.monotonic() - started:.1f} s: the first request won't wait")


def warn_if_scaled(lab: Lab, gateway_reruns: bool) -> None:
    """A gateway at more than one replica: a probe left it so, or someone scaled it by hand. Only the litellm step
    puts it back to the lab config's one."""
    replicas = lab.kube.kubectl(
        "get", "deployment", GATEWAY.name, "--ignore-not-found", "-o", "jsonpath={.spec.replicas}",
        namespace=GATEWAY.namespace,
    )  # fmt: skip
    if replicas.strip() in ("", "1"):
        return
    fix = (
        "the litellm step puts it back" if gateway_reruns else "`llm-bonsai apply --only litellm --force` puts it back"
    )
    report.warning(
        f"the gateway runs {replicas.strip()} replicas, not one: a probe left it so, or it was scaled by hand; {fix}"
    )


def recorded_access(lab: Lab) -> Access:
    """How people reach the pages, refusing to guess for a platform with network exposure whose cluster has no
    record of its lab host: guessing local would remove its Ingresses and move Langfuse's login to localhost."""
    if lab.host_facts is None and ingress_installed(lab.kube):
        raise LabError(
            "this cluster serves the platform through an ingress, but has no record of what its lab host publishes; "
            "run `llm-bonsai host up` on the lab host first"
        )
    return lab.access
