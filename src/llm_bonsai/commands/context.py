"""What a command takes from the Typer context: the `Lab` the root command opened."""

import typer

from llm_bonsai.clients.lab import Lab
from llm_bonsai.core import apply
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import Installer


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


def confirm_lab_config(lab: Lab, yes: bool = False) -> None:
    """Before a step applies this machine's lab config: ask when another machine applied a different one, so a
    stale copy here doesn't quietly undo what it set up. `config pull` takes theirs instead."""
    shared = applied.shared_config(lab.kube)
    if yes or shared is None or shared.by == apply.this_machine(lab.kube) or apply.same_config(lab.config, shared):
        return
    newer = "" if apply.shared_config(shared.text) else ", with a newer llm-bonsai"
    typer.confirm(
        f"This machine's lab config differs from the one {shared.by} applied on {shared.at[:10]}{newer} "
        f"(`llm-bonsai config pull` takes theirs; `apply --yes` skips this question). "
        f"Apply this machine's{on_lab_host(lab)}?",
        abort=True,
    )
