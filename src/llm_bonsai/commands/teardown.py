"""`llm-bonsai teardown`: remove the lab and its data, or the whole cluster."""

from typing import Annotated

import typer

from llm_bonsai.commands.context import installer_of, lab_of
from llm_bonsai.core.install import infra


def command(
    ctx: typer.Context,
    cluster: Annotated[
        bool, typer.Option("--cluster", help="Delete the lab's whole minikube profile instead.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Uninstall the lab and all its data (model downloads, traces), keeping the cluster and its operators."""
    location = lab_of(ctx).location
    profile = location.minikube_profile
    if cluster:
        location.require_lab_host("teardown --cluster")
    if not yes:
        what = f"the whole minikube profile {profile!r}" if cluster else "the lab's releases and all their data"
        typer.confirm(f"Delete {what}?", abort=True)
    if cluster:
        infra.delete_cluster(profile)
    else:
        installer_of(ctx).uninstall()
