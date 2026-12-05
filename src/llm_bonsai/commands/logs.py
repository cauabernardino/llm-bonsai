"""`llm-bonsai logs`: what a piece of the platform prints, through kubectl."""

from contextlib import suppress
from datetime import UTC, datetime
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.commands.context import lab_of
from llm_bonsai.commands.status import exit_line
from llm_bonsai.core import logs
from llm_bonsai.errors import LabError

NAMES = [logs.slug(component) for component in COMPONENTS]


def command(
    ctx: typer.Context,
    component: Annotated[
        str,
        typer.Argument(
            help=f"The piece of the platform, as `status` lists it: {', '.join(NAMES)}.",
            autocompletion=lambda: NAMES,
            show_default=False,
        ),
    ],
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Keep printing new lines until Ctrl-C.")] = False,
    previous: Annotated[
        bool,
        typer.Option("--previous", "-p", help="What each container that restarted printed before it last exited."),
    ] = False,
    tail: Annotated[int, typer.Option(help="Only the last N lines of each container (-1: all).")] = -1,
) -> None:
    """Print what a piece of the platform logs: every container of every pod it has. Lines go to stdout and the
    notes to stderr, so it pipes."""
    if follow and previous:
        raise typer.BadParameter("--previous shows containers that already ended: there's nothing to follow")
    kube = lab_of(ctx).kube
    found = logs.find(component)
    pods = logs.pods_of(kube, found)
    if not previous:
        with suppress(KeyboardInterrupt):  # how --follow ends
            kube.kubectl_to_terminal(*logs.current_args(found, pods, follow, tail), namespace=found.namespace)
        return
    ended = logs.restarted(pods)
    if not ended:
        raise LabError(
            f"no container of {found.name} has restarted, so there's no earlier log: "
            f"`llm-bonsai logs {component}` shows the current one"
        )
    now = datetime.now(UTC)
    for pod, container in ended:
        assert container.last_state.terminated is not None  # restarted() keeps only those
        times = "time" if container.restart_count == 1 else "times"
        report.progress(
            f"{pod.name}/{container.name}, restarted {container.restart_count} {times}; "
            f"{exit_line(container.last_state.terminated, now)}:"
        )
        kube.kubectl_to_terminal(
            "logs", pod.name, "-c", container.name, "--previous", f"--tail={tail}", namespace=found.namespace
        )
