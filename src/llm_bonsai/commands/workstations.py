"""`llm-bonsai join` and `llm-bonsai workstations`: the machines that drive the lab, each with its own identity."""

import json
import os
import shlex
import sys
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.catalog import INGRESS_NAMESPACE
from llm_bonsai.clients.shell import run
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.config.location import KUBECONFIG
from llm_bonsai.core import workstations
from llm_bonsai.core.install.ingress import CA_CERTIFICATE, CA_FILE
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The workstations that drive the lab, each with a certificate of its own: list them, or revoke one.",
    no_args_is_help=True,
)


def join(
    ctx: typer.Context,
    lab_host: Annotated[str, typer.Argument(help="The lab host over SSH, such as you@192.168.1.20.")],
    name: Annotated[
        str | None, typer.Option("--name", help="This workstation's name in the lab. Default: this machine's.")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Replace this lab home's kubeconfig without asking.")
    ] = False,
) -> None:
    """Drive the lab on another machine from this one, with a certificate of this workstation's own.

    Over SSH, the lab host signs a request whose private key never leaves this machine, and binds it to the
    lab's admin rights. This writes the kubeconfig, and the lab's CA if it has one, into the lab home.
    Joining again renews the certificate, which lasts a year; `workstations remove` revokes it.
    """
    lab = lab_of(ctx)
    name = workstations.checked_name(name or workstations.default_name())
    path = lab.location.home / KUBECONFIG
    if path.exists() and not yes:
        typer.confirm(f"Replace {path} with this workstation's own?", abort=True)
    key = workstations.new_key()
    remote = f"llm-bonsai workstations add {name}"  # a login shell: ~/.local/bin, where uv puts tools, is on PATH
    answer = run("ssh", lab_host, f"sh -lc {shlex.quote(remote)}", stdin=workstations.signing_request(key, name))
    issued = workstations.Issued.model_validate_json(answer)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.chmod(0o600)  # it holds this workstation's private key
    path.write_text(json.dumps(workstations.kubeconfig(issued, key), indent=2))
    report.line(
        ("✓ joined ", "bold green"),
        f"as {name}, through {issued.server}; the certificate expires {issued.expires[:10]}",
    )
    pages_ca = lab.kube.secret_data(INGRESS_NAMESPACE, CA_CERTIFICATE)
    if pages_ca is not None:
        (lab.location.home / CA_FILE).write_text(pages_ca["tls.crt"])
        report.note(f"The lab's CA is in {lab.location.home / CA_FILE}: trust it where you open the pages.")
        report.note("Next: `llm-bonsai status`.")
    else:
        report.note("Next: `llm-bonsai setup all`, which sets the lab up from here and saves its CA.")


@app.command("add", hidden=True)
def add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The workstation's name.")],
) -> None:
    """Sign a workstation's certificate request, read on stdin, and print what `join` needs as JSON.

    `join` runs it over SSH on the lab host; the address recorded is the one SSH reports.
    """
    lab = lab_of(ctx)
    request_pem = sys.stdin.read()
    address = os.environ.get("SSH_CLIENT", "").split(" ")[0] or "unknown"
    issued = workstations.issue(lab.kube, lab.access, workstations.checked_name(name), request_pem, address)
    sys.stdout.write(issued.model_dump_json() + "\n")  # stdout carries only this: `join` parses it


@app.command("list")
def list_command(ctx: typer.Context) -> None:
    """The workstations that joined the lab: where from, when, and when their certificates expire."""
    lab = lab_of(ctx)
    found = workstations.joined(lab.kube)
    if not found:
        report.note("No workstation has joined yet: `llm-bonsai join you@<lab host>` on one.")
        return
    this = workstations.this_workstation(lab.kube)
    table = report.table("workstation", "address", "joined", "expires")
    for workstation in found:
        label = f"{workstation.name} (this machine)" if workstation.name == this else workstation.name
        table.add_row(label, workstation.address, workstation.joined[:10], workstation.expires[:10])
    report.show(table)


@app.command("remove")
def remove(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The workstation to revoke.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Revoke a workstation: its certificate no longer grants anything. `join` from it again to restore it."""
    lab = lab_of(ctx)
    if not yes:
        itself = (
            " This is the workstation you're on: you'll lose access from here."
            if (name == workstations.this_workstation(lab.kube))
            else ""
        )
        typer.confirm(f"Revoke workstation {name}{on_lab_host(lab)}?{itself}", abort=True)
    if not workstations.remove(lab.kube, name):
        raise LabError(f"no workstation named {name}; `llm-bonsai workstations list` shows them")
    report.line(("✓ revoked ", "bold green"), name)
