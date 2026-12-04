"""`llm-bonsai teardown`: remove the platform and its data, keeping the cluster."""

from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.commands import host
from llm_bonsai.commands.context import installer_of, lab_of, on_lab_host


def command(
    ctx: typer.Context,
    cluster: Annotated[
        bool, typer.Option("--cluster", hidden=True, help="Gone in 0.5: `llm-bonsai host down`.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Uninstall the platform and all its data (model downloads, traces), keeping the cluster, its operators and the
    platform's credentials. `llm-bonsai host down` deletes the whole cluster instead."""
    if cluster:
        report.warning("`teardown --cluster` is now `llm-bonsai host down`; running that")
        host.down(ctx, yes)
        return
    lab = lab_of(ctx)
    if not yes:
        typer.confirm(f"Delete the platform's releases and all their data{on_lab_host(lab)}?", abort=True)
    installer_of(ctx).uninstall()
