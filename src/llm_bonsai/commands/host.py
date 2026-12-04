"""`llm-bonsai host`: the lab host's machine and the cluster on it. Run on the lab host."""

from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.commands.context import installer_of, lab_of
from llm_bonsai.core.install import infra, preflight

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab host's machine and the platform's cluster on it. Run these on the lab host.",
    no_args_is_help=True,
)


@app.command("check")
def check(ctx: typer.Context) -> None:
    """Check this machine against the hard requirements (OS, Docker memory and CPUs, disk, tool versions). Read-only."""
    lab = lab_of(ctx)
    lab.location.require_lab_host("host check")
    if not preflight.run(lab.location.kube_context, lab.host_config.cluster):
        raise typer.Exit(code=1)


@app.command("up")
def up(ctx: typer.Context) -> None:
    """Start the platform's own minikube profile as host.toml says (default 6 CPUs, 14 GiB, 40 GB), plus metrics-server.

    With [publish] in host.toml, a new cluster also publishes the HTTPS and Kubernetes API ports on this machine.
    Either way, what it runs is recorded in the cluster, for workstations. On a cluster that exists, it starts it if
    it's stopped, and warns about what host.toml asks for that only a new cluster gets.
    """
    lab = lab_of(ctx)
    lab.location.require_lab_host("host up")
    host = lab.host_config
    infra.create_cluster(lab.location.minikube_profile, host)
    found = installer_of(ctx).record_host(host)
    report.line(("✓ lab host: ", "bold green"), found.describe())
    if found.publish is None:
        report.note("Next: `llm-bonsai apply`.")
    else:
        report.note(
            "Next, on your workstation: `llm-bonsai join you@<this machine>`, then `llm-bonsai apply` "
            "(docs/install.md)."
        )


@app.command("down")
def down(
    ctx: typer.Context, yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False
) -> None:
    """Delete the platform's whole minikube profile: the cluster, all the platform's data, and its credentials.

    `credentials backup FILE` keeps a copy of the credentials first. `teardown` removes the platform but keeps the
    cluster and the credentials.
    """
    lab = lab_of(ctx)
    lab.location.require_lab_host("host down")
    profile = lab.location.minikube_profile
    if not yes:
        typer.confirm(
            f"Delete the whole minikube profile {profile!r}, and the platform's credentials with it "
            "(`credentials backup` keeps a copy)?",
            abort=True,
        )
    infra.delete_cluster(profile)
