"""`llm-bonsai host`: the lab host's machine and the cluster on it.

On the lab host they run here. From a workstation they run on the lab host over SSH (core/remote.py), by the
target `host add` or `join` recorded, with the same llm-bonsai version on both machines.
"""

import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from typing import Annotated

import typer

from llm_bonsai import __version__, report
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import installer_of, lab_of
from llm_bonsai.commands.workstations import join_lab_host, runs_the_lab
from llm_bonsai.config import host_config
from llm_bonsai.core import remote, workstations
from llm_bonsai.core.install import infra, preflight
from llm_bonsai.core.install.applied import newer_than_this
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab host's machine and the platform's cluster on it. From a workstation, they run on the lab host "
    "over SSH.",
    no_args_is_help=True,
)


def over_ssh(lab: Lab, args: Sequence[str], tty: bool = False) -> bool:
    """Run `llm-bonsai <args>` on the lab host when this lab home reaches it over SSH; whether it did."""
    target = lab.location.ssh_target
    if target is None:
        return False
    remote.require_same_version(target)
    run_there(target, args, tty)
    return True


def run_there(target: str, args: Sequence[str], tty: bool = False) -> None:
    """`llm-bonsai <args>` on the lab host, whose exit code becomes this command's."""
    code = remote.stream(target, remote.cli(args), tty)
    if code != 0:
        raise typer.Exit(code)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@app.command("add")
def add(
    ctx: typer.Context,
    target: Annotated[str, typer.Argument(help="The prepared lab host over SSH, such as you@192.168.1.20.")],
    domain: Annotated[
        str | None,
        typer.Option(
            "--domain",
            help="The name every machine resolves to the lab host, for a new host.toml. Default: sslip.io's name "
            "for the address SSH reaches it on.",
        ),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="This workstation's name in the platform. Default: this machine's.")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Replace this lab home's kubeconfig without asking.")
    ] = False,
) -> None:
    """Adopt a prepared machine as the lab host, from this workstation, and join it.

    It checks the preparation that needs a person or sudo (docs/install.md#1-prepare-the-lab-host), installs this
    llm-bonsai's version there, writes its host.toml with network exposure unless it has one, runs `host check`
    and `host up` there, then `join`s unless this lab home already did. Running it again changes only what's missing.
    """
    lab = lab_of(ctx)
    target = remote.checked_target(target)
    name = workstations.checked_name(name or workstations.default_name())
    if lab.location.ssh_target is None and lab.location.on_lab_host and runs_the_lab(lab):
        raise LabError("this machine is the lab host: run `host add` from a workstation")
    joined = already_joined(lab, target, name)
    kubeconfig = lab.location.kubeconfig
    if kubeconfig is not None and not joined and not yes:
        typer.confirm(f"Replace {kubeconfig} with a kubeconfig for {target}?", abort=True)

    report.progress(f"Checking {target}'s preparation…")
    found = remote.survey(target)
    missing = remote.missing_steps(found)
    if missing:
        raise LabError(
            f"{target} isn't prepared yet ({remote.PREPARE}): " + "; ".join(missing) + ". Then run this again."
        )
    theirs = remote.installed_version(target)
    if theirs != __version__:
        if theirs is not None and newer_than_this(theirs):
            raise LabError(remote.version_mismatch(target, theirs))
        report.progress(f"Installing llm-bonsai {__version__} on {target}…")
        remote.install_cli(target)
    if found.has_host_config:
        kept = f"; --domain {domain} isn't applied" if domain else ""
        report.note(f"{target} has a host.toml already: kept as it is{kept} (`llm-bonsai host config` edits it).")
    else:
        domain = host_config.checked_domain(domain or remote.default_domain(found.address))
        remote.call(target, remote.cli(["config", "init", "--host", "--domain", domain]))
        report.line(("✓ wrote ", "bold green"), f"host.toml on {target}, publishing on {domain}")
    report.section(f"host check, on {target}")
    run_there(target, ["host", "check"])
    report.section(f"host up, on {target}")
    run_there(target, ["host", "up"])
    if joined:
        report.line(("✓ ", "bold green"), f"this workstation joined {target} already, as {name}")
        return
    report.section("join")
    join_lab_host(lab, target, name, yes=True)  # asked above, before touching the lab host


def already_joined(lab: Lab, target: str, name: str) -> bool:
    """Whether this lab home reaches `target`'s platform as `name`, so joining again would only renew."""
    if lab.location.ssh_target != target or lab.location.kubeconfig is None:
        return False
    try:
        return workstations.this_workstation(lab.kube) == name
    except LabError:
        return False


@app.command("check")
def check(ctx: typer.Context) -> None:
    """Check the lab host against the hard requirements (OS, Docker memory and CPUs, disk, tool versions). Read-only."""
    lab = lab_of(ctx)
    if over_ssh(lab, ["host", "check"]):
        return
    lab.location.require_lab_host("host check")
    if not preflight.run(lab.location.kube_context, lab.host_config.cluster):
        raise typer.Exit(code=1)


@app.command("up")
def up(ctx: typer.Context) -> None:
    """Start the platform's own minikube profile as host.toml says (default 6 CPUs, 14 GiB, 40 GB), plus metrics-server.

    With [publish] in host.toml, a new cluster also publishes the HTTPS and Kubernetes API ports on the lab host.
    Either way, what it runs is recorded in the cluster, for workstations. On a cluster that exists, it starts it if
    it's stopped, and warns about what host.toml asks for that only a new cluster gets.
    """
    lab = lab_of(ctx)
    if over_ssh(lab, ["host", "up"]):
        return
    lab.location.require_lab_host("host up")
    host = lab.host_config
    infra.create_cluster(lab.location.minikube_profile, host)
    found = installer_of(ctx).record_host(host)
    report.line(("✓ lab host: ", "bold green"), found.describe())
    if found.publish is None:
        report.note("Next: `llm-bonsai apply`.")
    else:
        report.note(
            "Next, from the workstation: `llm-bonsai apply`, after `llm-bonsai join you@<this machine>` if it hasn't "
            "joined (docs/install.md)."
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
    target = lab.location.ssh_target
    if target is not None:
        remote.require_same_version(target)
        if not yes:
            typer.confirm(
                f"Delete the platform's whole cluster on {target}, and its credentials with it "
                "(`credentials backup` keeps a copy)?",
                abort=True,
            )
        run_there(target, ["host", "down", "--yes"])
        return
    lab.location.require_lab_host("host down")
    profile = lab.location.minikube_profile
    if not yes:
        typer.confirm(
            f"Delete the whole minikube profile {profile!r}, and the platform's credentials with it "
            "(`credentials backup` keeps a copy)?",
            abort=True,
        )
    infra.delete_cluster(profile)


@app.command("config")
def config(ctx: typer.Context) -> None:
    """Open the lab host's host.toml in $EDITOR there, or print it when this isn't a terminal.

    `host up` applies what changed: the domain at once, the cluster's size and ports only to a new cluster.
    """
    lab = lab_of(ctx)
    if over_ssh(lab, ["host", "config"], tty=interactive()):
        return
    lab.location.require_lab_host("host config")
    path = lab.location.home / host_config.FILE_NAME
    if not path.exists():
        raise LabError(f"no {path}: `llm-bonsai config init --host` writes one")
    if not interactive():
        sys.stdout.write(path.read_text())
        return
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    subprocess.run([*shlex.split(editor), str(path)], check=False)
    host_config.load(lab.location.home)  # a mistake shows now, not at the next `host up`
    report.note("`llm-bonsai host up` applies it.")


@app.command("upgrade")
def upgrade(ctx: typer.Context) -> None:
    """Move the lab host's llm-bonsai to this one's version, from PyPI. Run it on a workstation."""
    lab = lab_of(ctx)
    target = lab.location.ssh_target
    if target is None:
        raise LabError(
            "this lab home has no SSH target for a lab host: on the lab host itself, "
            "`uv tool install llm-bonsai@latest`"
        )
    theirs = remote.installed_version(target)
    if theirs == __version__:
        report.line(("✓ ", "bold green"), f"{target} already runs llm-bonsai {__version__}")
        return
    if theirs is not None and newer_than_this(theirs):
        raise LabError(remote.version_mismatch(target, theirs))
    remote.install_cli(target)
    report.line(("✓ ", "bold green"), f"{target} runs llm-bonsai {__version__}, as this machine does")
