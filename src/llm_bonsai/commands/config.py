"""`llm-bonsai config`: write a starter bonsai.toml, and show the effective lab config."""

import contextlib
import getpass
import shutil
import sys
from enum import StrEnum
from typing import Annotated

import tomli_w
import typer
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config import host_config, lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import HostSettings
from llm_bonsai.core import apply
from llm_bonsai.core.install import applied
from llm_bonsai.core.ollama import undeclared_downloads
from llm_bonsai.core.pages import domain_warning
from llm_bonsai.core.remote import describe_lab_host
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab config (bonsai.toml: ports, model groups, Ollama's memory, teams), the lab host's host config "
    "(host.toml: the cluster's size, what it publishes).",
    no_args_is_help=True,
)


NOT_PUBLISHED = Text("not published", style="dim")


class ShowFormat(StrEnum):
    table = "table"
    toml = "toml"


def login_name() -> str:
    """Who runs this, for the lab team's member; `me` where the system can't say (a container's bare uid)."""
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "me"


@app.command("init")
def init(
    ctx: typer.Context,
    host: Annotated[
        bool, typer.Option("--host", help="Write host.toml instead: the lab host's cluster size and published ports.")
    ] = False,
    domain: Annotated[
        str | None,
        typer.Option(
            "--domain",
            help="With --host: publish the platform to the network on this domain, e.g. 192-168-1-20.sslip.io.",
        ),
    ] = None,
) -> None:
    """Write a commented bonsai.toml (the platform) or host.toml (the lab host) with every default, to edit.

    Creates the lab home if needed, and never overwrites a file.
    """
    if domain is not None and not host:
        raise LabError("--domain goes in host.toml: use it with --host")
    home = lab_of(ctx).location.home
    path = host_config.write_starter(home, domain) if host else lab_config.write_starter(home, login_name())
    report.line(("wrote ", "bold green"), str(path), " — edit it, then `llm-bonsai config show`")


@app.command("show")
def show(
    ctx: typer.Context,
    fmt: Annotated[
        ShowFormat,
        typer.Option(
            "--format",
            help="table: each setting, where it comes from and what applies it. "
            "toml: the effective lab config (bonsai.toml) as a current-version file.",
        ),
    ] = ShowFormat.table,
) -> None:
    """Print the effective host config and lab config: the files' values, and the defaults for what they leave out.

    On the lab host, host.toml is shown next to what its cluster runs; elsewhere, what the cluster records.
    """
    lab = lab_of(ctx)
    config = lab.config
    if fmt is ShowFormat.toml:
        # Not through rich, which would wrap long lines: this output is meant to be saved as a file.
        sys.stdout.write(tomli_w.dumps(lab_config.document(config)))
        return
    with contextlib.suppress(LabError):  # no cluster or context yet: the config is still worth showing
        report.line(("Lab host ", "bold"), describe_lab_host(lab.kube))
    facts = show_host(lab)
    report.console.print()
    if config.path is None:
        source = (
            f"no {lab_config.FILE_NAME} in {lab.location.home}: built-in defaults (`llm-bonsai config init` writes one)"
        )
    else:
        source = str(config.path)
    report.line(("Lab config ", "bold"), source)
    if facts is not None:  # the cluster answers
        show_shared(lab)
    table = report.table("setting", "value", "from", "applied by")
    for key, value, set_in_file in lab_config.settings(config):
        table.add_row(key, value, "file" if set_in_file else Text("default", style="dim"), lab_config.applied_by(key))
    report.show(table)
    undeclared = undeclared_downloads(lab.kube, config)
    if undeclared:
        report.note(
            f"Ollama also has {', '.join(undeclared)} on disk, from model groups no longer declared. "
            "`llm-bonsai models rm` deletes one."
        )
    if facts is not None:
        access = Access(config.ports, facts.publish)
        show_drift(lab, facts)
        warning = domain_warning(access)
        if warning:
            report.warning(warning)


def show_shared(lab: Lab) -> None:
    """Whether this file is the lab config every workstation shares: the one last applied, from wherever."""
    shared = applied.shared_config(lab.kube)
    if shared is None:
        report.line(("Shared ", "bold"), "not yet: the next `llm-bonsai apply` shares this one")
        return
    origin = f"the one {shared.by} applied on {shared.at[:10]}"
    if apply.shared_config(shared.text) is None:
        report.line(("Shared ", "bold yellow"), f"{origin}, written by a newer llm-bonsai: upgrade to read it")
    elif apply.same_config(lab.config, shared):
        report.line(("Shared ", "bold"), f"this file is {origin}")
    else:
        report.line(
            ("Shared ", "bold yellow"),
            f"this file differs from {origin}: `llm-bonsai config pull` takes theirs, `llm-bonsai apply` applies "
            "this one",
        )


@app.command("pull")
def pull(
    ctx: typer.Context,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Replace this lab home's bonsai.toml without asking.")
    ] = False,
) -> None:
    """Take the shared lab config, the bonsai.toml last applied from any workstation, into this lab home.

    A bonsai.toml already here is kept as bonsai.toml.before-pull.
    """
    lab = lab_of(ctx)
    shared = applied.shared_config(lab.kube)
    if shared is None:
        raise LabError("no lab config is shared yet: `llm-bonsai apply` from the workstation that has it shares it")
    path = lab.location.home / lab_config.FILE_NAME
    lab_config.parse(shared.text, path, notice=False)  # one this llm-bonsai can't read would only fail later
    if path.exists() and path.read_text() == shared.text:
        report.line(("✓ ", "bold green"), f"{path} is already the lab config {shared.by} applied")
        return
    if path.exists():
        if not yes:
            typer.confirm(f"Replace {path} with the lab config {shared.by} applied on {shared.at[:10]}?", abort=True)
        shutil.copy2(path, path.with_name(f"{lab_config.FILE_NAME}.before-pull"))
    if shared.text:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        pulling = path.with_name(f".{lab_config.FILE_NAME}.pulling")
        pulling.write_text(shared.text)
        pulling.replace(path)  # all at once: a failed write never leaves the lab home without its file
        report.line(("✓ wrote ", "bold green"), f"{path}: the lab config {shared.by} applied on {shared.at[:10]}")
    else:
        path.unlink(missing_ok=True)
        report.line(
            ("✓ ", "bold green"), f"{shared.by} applied the built-in defaults: this lab home has no bonsai.toml"
        )


def show_drift(lab: Lab, facts: HostSettings) -> None:
    """Which steps haven't applied the lab config as it is now: what `apply` would run."""
    changes = apply.changes(lab.kube, lab.credentials, lab.config, facts.publish, facts.cluster.gpus)
    if not changes:
        report.line(("Applied ", "bold"), "the platform runs this lab config")
        return
    steps = ", ".join(change.step for change in changes)
    report.line(("Not applied ", "bold yellow"), f"to {steps} yet: `llm-bonsai apply` runs what changed")


def show_host(lab: Lab) -> HostSettings | None:
    """The lab host's side: its host.toml, when this is the lab host, next to what the cluster records it runs.
    Returns that record, read once: an unreachable cluster would make each read wait out its timeout."""
    try:
        facts, unreadable = lab.host_facts, None
    except LabError as error:
        facts, unreadable = None, error
    host = lab.host_config if lab.location.on_lab_host else None
    if host is None:
        report.line(
            ("Host config ", "bold"), "host.toml is on the lab host" + ("; its cluster records:" if facts else "")
        )
        if facts is not None:
            table = report.table("setting", "cluster runs")
            for key in host_config.KEYS:
                table.add_row(key, facts.values().get(key, NOT_PUBLISHED))
            report.show(table)
    else:
        source = (
            str(host.path)
            if host.path
            else f"no {host_config.FILE_NAME} in {lab.location.home}: built-in defaults "
            "(`config init --host` writes one)"
        )
        report.line(("Host config ", "bold"), source)
        wanted, recorded = host.values(), facts.values() if facts else {}
        table = report.table("setting", "value", "from", "cluster runs")
        for key in host_config.KEYS:
            if facts is None:
                runs: str | Text = Text("unknown", style="dim")
            else:
                differs = recorded.get(key) != wanted.get(key)
                runs = Text(recorded.get(key, "not published"), style="yellow" if differs else "")
            from_file = "file" if key in host.set_in_file else Text("default", style="dim")
            table.add_row(key, wanted.get(key, NOT_PUBLISHED), from_file, runs)
        report.show(table)
        if facts is not None and wanted != recorded:
            report.note(
                "In yellow, what the cluster runs differs from host.toml. `host up` records a new domain; "
                "the size and ports apply to a new cluster only (`host down`, then `host up`)."
            )
    if unreadable is not None:
        report.note(f"Couldn't read what the lab host runs: {unreadable}")
    elif facts is None:
        report.note("The cluster has no record of its lab host yet: `llm-bonsai host up` on the lab host adds it.")
    return facts
