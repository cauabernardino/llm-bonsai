"""`llm-bonsai join` and `llm-bonsai workstations`: the machines that drive the platform, each with its own identity."""

import contextlib
import json
import os
import shlex
import sys
from datetime import UTC, datetime
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import INGRESS_NAMESPACE
from llm_bonsai.clients.lab import Lab
from llm_bonsai.clients.shell import run
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.config import lab_config
from llm_bonsai.config.location import KUBECONFIG
from llm_bonsai.core import apply, remote, workstations
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.ingress import CA_CERTIFICATE, CA_FILE
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The workstations that drive the platform, each with a certificate of its own: list them, or revoke one.",
    no_args_is_help=True,
)


def join(
    ctx: typer.Context,
    lab_host: Annotated[str, typer.Argument(help="The lab host over SSH, such as you@192.168.1.20.")],
    name: Annotated[
        str | None, typer.Option("--name", help="This workstation's name in the platform. Default: this machine's.")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Replace this lab home's kubeconfig without asking.")
    ] = False,
) -> None:
    """Drive the platform on another machine from this one, with a certificate of this workstation's own.

    Over SSH, the lab host signs a request whose private key never leaves this machine, and binds it to the
    platform's admin rights. This writes the kubeconfig, and the platform's CA if it has one, into the lab home.
    The certificate lasts a year: joining again issues a new one. `workstations remove` revokes it. The lab home
    keeps the SSH target, which the `host` commands run through.
    """
    join_lab_host(lab_of(ctx), lab_host, name, yes)


def join_lab_host(lab: Lab, lab_host: str, name: str | None, yes: bool) -> None:
    lab_host = remote.checked_target(lab_host)
    name = workstations.checked_name(name or workstations.default_name())
    if lab.location.on_lab_host and runs_the_lab(lab):
        raise LabError("this machine is the lab host: it drives the platform already, without joining")
    path = lab.location.home / KUBECONFIG
    renew = False
    if path.exists():
        with contextlib.suppress(LabError):  # a kubeconfig that no longer works is replaced all the same
            renew = workstations.this_workstation(lab.kube) == name
        if not yes:
            typer.confirm(f"Replace {path}?", abort=True)
    key = workstations.new_key()
    issued = ask_lab_host(lab_host, name, workstations.signing_request(key, name), renew)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.chmod(0o600)  # it holds this workstation's private key
    path.write_text(json.dumps(workstations.kubeconfig(issued, key, lab.location.kube_context), indent=2))
    remote.remember(lab.location, lab_host)
    report.line(
        ("✓ joined ", "bold green"),
        f"as {name}, through {issued.server}; the certificate expires {issued.expires[:10]}",
    )
    config_path = lab.location.home / lab_config.FILE_NAME
    shared = applied.shared_config(lab.kube)
    if shared is not None and shared.text and not config_path.exists():
        if apply.shared_config(shared.text) is None:
            report.note(f"The lab config {shared.by} applied needs a newer llm-bonsai: upgrade, then `config pull`.")
        else:
            config_path.write_text(shared.text)
            report.note(f"The lab config {shared.by} applied is in {config_path}: edit it, then `llm-bonsai apply`.")
    pages_ca = lab.kube.secret_data(INGRESS_NAMESPACE, CA_CERTIFICATE)
    if pages_ca is not None:
        (lab.location.home / CA_FILE).write_text(pages_ca["tls.crt"])
        report.note(f"The platform's CA is in {lab.location.home / CA_FILE}: trust it where you open the pages.")
        report.note("Next: `llm-bonsai status`.")
    else:
        report.note("Next: `llm-bonsai apply`, which sets the platform up from here and saves its CA.")


def runs_the_lab(lab: Lab) -> bool:
    """Whether kubectl's own config on this machine has the platform's context: the lab host's minikube does."""
    try:
        lab.kube.require_context()
    except LabError:
        return False
    return True


def ask_lab_host(lab_host: str, name: str, request_pem: str, renew: bool) -> workstations.Issued:
    """Run `workstations add` on the lab host over SSH, in a login shell: uv puts tools in ~/.local/bin, which
    a login shell's profile puts on PATH."""
    remote = f"llm-bonsai workstations add {name}" + (" --renew" if renew else "")  # the name is checked: safe
    try:
        answer = run("ssh", lab_host, f"sh -lc {shlex.quote(remote)}", stdin=request_pem)
    except LabError as error:
        if "exited with 127" in str(error):
            raise LabError(
                f"llm-bonsai isn't on the PATH of a login shell on {lab_host}: install it there with "
                f"`uv tool install` (into ~/.local/bin), and check `ssh {lab_host} sh -lc 'command -v llm-bonsai'`"
            ) from None
        said = str(error).rpartition("error: ")[2]  # what llm-bonsai on the lab host said, without ssh's argv
        if said != str(error):
            raise LabError(f"the lab host {lab_host} refused: {' '.join(said.split())}") from None
        raise
    # A login shell's profile may print lines of its own before the answer, which is always the last.
    lines = [line for line in answer.splitlines() if line.strip()]
    try:
        return workstations.Issued.model_validate_json(lines[-1] if lines else "")
    except ValidationError:
        raise LabError(
            f"`{remote}` on {lab_host} answered something other than a certificate: {answer[-300:]!r}"
        ) from None


@app.command("add", hidden=True)
def add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The workstation's name.")],
    renew: Annotated[bool, typer.Option("--renew", help="The workstation holding the name asks again.")] = False,
) -> None:
    """Sign a workstation's certificate request, read on stdin, and print what `join` needs as JSON.

    `join` runs it over SSH on the lab host; the address recorded is the one SSH reports.
    """
    lab = lab_of(ctx)
    request_pem = sys.stdin.read()
    address = os.environ.get("SSH_CLIENT", "").split(" ")[0] or "unknown"
    issued = workstations.issue(lab.kube, lab.access, workstations.checked_name(name), request_pem, address, renew)
    sys.stdout.write(issued.model_dump_json() + "\n")  # stdout carries only this: `join` parses it


@app.command("list")
def list_command(ctx: typer.Context) -> None:
    """The workstations that joined the platform: where from, when, and when their certificates expire."""
    lab = lab_of(ctx)
    found = workstations.joined(lab.kube)
    if not found:
        report.note("No workstation has joined yet: `llm-bonsai join you@<lab host>` on one.")
        return
    this = workstations.this_workstation(lab.kube)
    now = datetime.now(UTC)
    table = report.table("workstation", "address", "joined", "expires")
    for workstation in found:
        label = f"{workstation.name} (this machine)" if workstation.name == this else workstation.name
        expires: str | Text = workstation.expires[:10]
        if workstation.expired(now):
            expires = Text(f"{workstation.expires[:10]}, expired: `join` again", style="yellow")
        table.add_row(label, workstation.address, workstation.joined[:10], expires)
    report.show(table)


@app.command("remove")
def remove(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The workstation to revoke.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Revoke a workstation: its certificate no longer grants anything. `join` from it again to restore it."""
    lab = lab_of(ctx)
    name = workstations.checked_name(name)
    if name not in {workstation.name for workstation in workstations.joined(lab.kube)}:
        raise LabError(f"no workstation named {name}; `llm-bonsai workstations list` shows them")
    if not yes:
        itself = (
            " This is the workstation you're on: you'll lose access from here."
            if (name == workstations.this_workstation(lab.kube))
            else ""
        )
        typer.confirm(f"Revoke workstation {name}{on_lab_host(lab)}?{itself}", abort=True)
    if not workstations.remove(lab.kube, name):  # removed meanwhile, from another machine
        raise LabError(f"no workstation named {name}; `llm-bonsai workstations list` shows them")
    report.line(("✓ revoked ", "bold green"), name)
