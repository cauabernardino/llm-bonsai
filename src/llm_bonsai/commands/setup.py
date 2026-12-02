"""`llm-bonsai setup`: build the platform, one step at a time or all at once."""

from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import (
    HelpAwareGroup,
    asking_for_help,
    confirm_lab_config,
    installer_of,
    lab_of,
    on_lab_host,
)
from llm_bonsai.config.access import Access
from llm_bonsai.core import apply, teams
from llm_bonsai.core.install import infra, preflight, prometheus
from llm_bonsai.core.pages import ingress_installed
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="Build the platform, one step at a time or all at once. Every step is safe to re-run.",
    no_args_is_help=True,
    cls=HelpAwareGroup,
)


# The steps that only run on the lab host refuse by themselves.
ON_LAB_HOST_ONLY = {"preflight", "cluster"}
# The steps that apply the lab config (ollama, langfuse, litellm, teams, all) check it against the shared one first,
# and share it after.
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Apply this machine's lab config without asking.")]


@app.callback()
def where(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand in ON_LAB_HOST_ONLY or asking_for_help(ctx):
        return
    host = lab_of(ctx).kube.remote_host()
    if host:
        report.note(f"Setting up the platform on the lab host {host}, through its Kubernetes API.")


def recorded_access(lab: Lab) -> Access:
    """How people reach the pages, refusing to guess for a platform with network exposure whose cluster has no
    record of its lab host: guessing local would remove its Ingresses and move Langfuse's login to localhost."""
    if lab.host_facts is None and ingress_installed(lab.kube):
        raise LabError(
            "this cluster serves the platform through an ingress, but has no record of what its lab host publishes; "
            "run `llm-bonsai setup cluster` on the lab host first"
        )
    return lab.access


@app.command("preflight")
def preflight_command(ctx: typer.Context) -> None:
    """Check the host against the hard requirements (OS, Docker memory and CPUs, disk, tool versions). Read-only."""
    lab = lab_of(ctx)
    lab.location.require_lab_host("setup preflight")
    if not preflight.run(lab.location.kube_context, lab.host_config.cluster):
        raise typer.Exit(code=1)


@app.command("cluster")
def cluster(ctx: typer.Context) -> None:
    """Start the platform's own minikube profile as host.toml says (default 6 CPUs, 14 GiB, 40 GB), plus metrics-server.

    With [publish] in host.toml, a new cluster also publishes the HTTPS and Kubernetes API ports on this
    machine. Either way, what it runs is recorded in the cluster, for workstations.
    """
    lab = lab_of(ctx)
    lab.location.require_lab_host("setup cluster")
    host = lab.host_config
    infra.create_cluster(lab.location.minikube_profile, host)
    found = installer_of(ctx).record_host(host)
    report.line(("✓ lab host: ", "bold green"), found.describe())
    if found.publish is None:
        report.note("Next: `llm-bonsai setup all`.")
    else:
        report.note(
            "Next, on your workstation: `llm-bonsai join you@<this machine>`, then `llm-bonsai setup all` "
            "(docs/install.md)."
        )


@app.command("namespaces")
def namespaces(ctx: typer.Context) -> None:
    """Create the gateway, models and observability namespaces, and the network policies between them."""
    installer_of(ctx).install_namespaces()


@app.command("secrets")
def secrets(
    ctx: typer.Context,
    force: Annotated[
        bool, typer.Option("--force", help="Generate missing values even if the platform already has its Secrets.")
    ] = False,
) -> None:
    """Fill the platform's credentials with random dev secrets, keeping existing ones; apply each component's
    Secrets."""
    installer_of(ctx).install_secrets(force)


@app.command("ollama")
def ollama(ctx: typer.Context, yes: Yes = False) -> None:
    """Install Ollama and pull the lab config's models (first run: a few minutes)."""
    lab = lab_of(ctx)
    confirm_lab_config(lab, yes)
    installer_of(ctx).install_ollama(lab.config)
    apply.share(lab.kube, lab.config)


@app.command("postgres")
def postgres(ctx: typer.Context) -> None:
    """Install the gateway's Postgres (keys, teams, spend)."""
    installer_of(ctx).install_postgres()


@app.command("valkey")
def valkey(ctx: typer.Context) -> None:
    """Install Valkey, the gateway's shared cache and rate-limit store."""
    installer_of(ctx).install_valkey()


@app.command("cert-manager")
def cert_manager(ctx: typer.Context) -> None:
    """Install cert-manager, a prerequisite of the ClickHouse operator."""
    installer_of(ctx).install_cert_manager()


@app.command("clickhouse-operator")
def clickhouse_operator(ctx: typer.Context) -> None:
    """Install the ClickHouse operator, a prerequisite of the Langfuse chart."""
    installer_of(ctx).install_clickhouse_operator()


@app.command("langfuse")
def langfuse(ctx: typer.Context, yes: Yes = False) -> None:
    """Install Langfuse v4 with ClickHouse, Postgres, Valkey and SeaweedFS (first run: up to 15 min)."""
    lab = lab_of(ctx)
    confirm_lab_config(lab, yes)
    installer_of(ctx).install_langfuse(recorded_access(lab))
    apply.share(lab.kube, lab.config)


@app.command("litellm")
def litellm(
    ctx: typer.Context,
    set_values: Annotated[
        list[str] | None,
        typer.Option("--set", metavar="KEY=VALUE", help="One-off Helm override, e.g. gateway.replicaCount=2."),
    ] = None,
    yes: Yes = False,
) -> None:
    """Install the LiteLLM gateway (needs Postgres and Valkey). Re-run without --set to undo overrides."""
    lab = lab_of(ctx)
    confirm_lab_config(lab, yes)
    installer_of(ctx).install_litellm(lab.config, set_values or [])
    if not set_values:
        apply.share(lab.kube, lab.config)


@app.command("ingress")
def ingress(ctx: typer.Context) -> None:
    """With network exposure: Traefik, the platform's CA, and an Ingress per page over HTTPS. With local
    exposure: removes the Ingresses."""
    installer_of(ctx).install_ingress(recorded_access(lab_of(ctx)))


@app.command("all")
def all_steps(ctx: typer.Context, yes: Yes = False) -> None:
    """Run every step from namespaces to teams, in order: the whole platform but its cluster. Safe to re-run."""
    lab = lab_of(ctx)
    confirm_lab_config(lab, yes)
    matched: list[bool] = []

    def ensure_teams() -> None:
        lab.gateway.after_redeploy()  # the litellm step may have just replaced the gateway's pod
        with lab.gateway.admin() as admin:
            matches = teams.ensure_teams(
                admin, lab.credentials, teams.planned(lab.config), prune=False, confirm=lambda what: None
            )
        apply.record_teams(lab.kube, lab.config, matches)
        matched.append(matches)
        teams.warn_without_budget(lab.config)

    installer_of(ctx).install_all(lab.config, recorded_access(lab), then=[("teams", ensure_teams)])
    if all(matched):  # teams beyond the file left on the gateway: the platform doesn't run it as it is
        apply.share(lab.kube, lab.config)


@app.command("teams")
def teams_command(
    ctx: typer.Context,
    prune: Annotated[
        bool,
        typer.Option(
            "--prune",
            help="Also delete the teams and members the gateway has but the lab config doesn't, with their keys.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Apply this machine's lab config without asking; with --prune, delete without asking, but still "
            "stop if another machine applied a different lab config.",
        ),
    ] = False,
) -> None:
    """Create the probe teams and the lab config's, with a key per team and member in the platform's credentials.

    Safe to re-run.
    """
    lab = lab_of(ctx)
    confirm_lab_config(lab, yes and not prune)  # a stale lab config must never prune another machine's teams

    def confirm(what: str) -> None:
        if not yes:
            typer.confirm(f"Delete {what}{on_lab_host(lab)}, with their keys?", abort=True)

    with lab.gateway.admin() as admin:
        matches = teams.ensure_teams(admin, lab.credentials, teams.planned(lab.config), prune=prune, confirm=confirm)
    apply.record_teams(lab.kube, lab.config, matches)
    if matches:  # with teams beyond the file left on the gateway, the platform doesn't run it as it is
        apply.share(lab.kube, lab.config)
    teams.warn_without_budget(lab.config)


@app.command("prometheus")
def prometheus_command(ctx: typer.Context) -> None:
    """Optional: one Prometheus pod scraping the gateway with a key limited to /metrics (needs the gateway)."""
    lab = lab_of(ctx)
    with lab.gateway.admin() as admin:
        scrape_key = prometheus.ensure_scrape_key(admin, lab.credentials)
    installer_of(ctx).install_prometheus(scrape_key)
    prometheus_url = lab.access.url("prometheus")
    report.line(("✓ Prometheus is up; ", "bold green"), f"`llm-bonsai ui` lists it: {prometheus_url}")
