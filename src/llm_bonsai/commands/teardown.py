"""`llm-bonsai teardown`: remove the platform and its data, or the whole cluster."""

from typing import Annotated

import typer

from llm_bonsai.commands.context import installer_of, lab_of, on_lab_host
from llm_bonsai.core.install import infra


def command(
    ctx: typer.Context,
    cluster: Annotated[
        bool, typer.Option("--cluster", help="Delete the platform's whole minikube profile instead.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Uninstall the platform and all its data (model downloads, traces), keeping the cluster, its operators and the
    platform's credentials. With --cluster, the credentials go too: `credentials backup FILE` keeps a copy."""
    lab = lab_of(ctx)
    profile = lab.location.minikube_profile
    if cluster:
        lab.location.require_lab_host("teardown --cluster")
    if not yes:
        what = (
            f"the whole minikube profile {profile!r}, and the platform's credentials with it (`credentials backup` "
            "keeps a copy)"
            if cluster
            else "the platform's releases and all their data"
        )
        typer.confirm(f"Delete {what}{on_lab_host(lab)}?", abort=True)
    if cluster:
        infra.delete_cluster(profile)
    else:
        installer_of(ctx).uninstall()
