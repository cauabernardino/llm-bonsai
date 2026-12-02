"""What a command takes from the Typer context: the `Lab` the root command opened."""

from typing import Any

import typer
from typer.core import TyperGroup

from llm_bonsai.clients.lab import Lab
from llm_bonsai.core import apply
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import Installer

ASKING_FOR_HELP = "llm_bonsai.asking_for_help"  # in ctx.meta, which the whole command tree shares


class HelpAwareGroup(TyperGroup):
    """A command group whose callback can tell that the command line only asks for help: Click runs the callback
    before the subcommand reads `--help`, and by then the arguments are no longer on the context."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:  # Any: Typer's own type is private
        ctx.meta[ASKING_FOR_HELP] = any(arg in ctx.help_option_names for arg in args)
        return super().parse_args(ctx, args)


def asking_for_help(ctx: typer.Context) -> bool:
    """For a group's callback: whether to skip what it does before a subcommand runs."""
    return ctx.resilient_parsing or bool(ctx.meta.get(ASKING_FOR_HELP))


def lab_of(ctx: typer.Context) -> Lab:
    lab = ctx.find_object(Lab)
    if lab is None:
        raise RuntimeError("no Lab on the context; commands must run under the root `llm-bonsai` app")
    return lab


def on_lab_host(lab: Lab) -> str:
    """on the lab host <name>, when the platform runs on another machine; nothing on the lab host itself."""
    host = lab.kube.remote_host()
    return f" on the lab host {host}" if host else ""


def installer_of(ctx: typer.Context) -> Installer:
    return Installer.of(lab_of(ctx))


def confirm_lab_config(lab: Lab, yes: bool) -> None:
    """Before a step applies this machine's lab config: ask when another machine applied a different one, so a
    stale copy here doesn't quietly undo what it set up. `config pull` takes theirs instead."""
    shared = applied.shared_config(lab.kube)
    if yes or shared is None or shared.by == apply.this_machine(lab.kube) or apply.same_config(lab.config, shared):
        return
    newer = "" if apply.shared_config(shared.text) else ", with a newer llm-bonsai"
    typer.confirm(
        f"This machine's lab config differs from the one {shared.by} applied on {shared.at[:10]}{newer} "
        f"(`llm-bonsai config pull` takes theirs; --yes skips this question). "
        f"Apply this machine's{on_lab_host(lab)}?",
        abort=True,
    )
