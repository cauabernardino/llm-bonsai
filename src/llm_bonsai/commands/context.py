"""What a command takes from the Typer context: the Lab the root command opened."""

import typer

from llm_bonsai.clients.lab import Lab
from llm_bonsai.core.install.infra import Installer


def lab_of(ctx: typer.Context) -> Lab:
    lab = ctx.find_object(Lab)
    if lab is None:
        raise RuntimeError("no Lab on the context; commands must run under the root `llm-bonsai` app")
    return lab


def on_lab_host(lab: Lab) -> str:
    """on the lab host <name>, when the lab runs on another machine; nothing on the lab host itself."""
    host = lab.kube.remote_host()
    return f" on the lab host {host}" if host else ""


def installer_of(ctx: typer.Context) -> Installer:
    return Installer.of(lab_of(ctx))
