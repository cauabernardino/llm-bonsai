"""`llm-bonsai config`: write a starter bonsai.toml, and show the effective lab config."""

import contextlib
import sys
from enum import StrEnum
from pathlib import Path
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
from llm_bonsai.core.ollama import undeclared_downloads
from llm_bonsai.core.pages import domain_warning
from llm_bonsai.core.remote import describe_lab_host, export_home
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab config (bonsai.toml: ports, model groups, Ollama's memory, teams), the lab host's host config "
    "(host.toml: the cluster's size, what it publishes), and lab homes for other machines.",
    no_args_is_help=True,
)


NOT_PUBLISHED = Text("not published", style="dim")


class ShowFormat(StrEnum):
    table = "table"
    toml = "toml"


@app.command("init")
def init(
    ctx: typer.Context,
    host: Annotated[
        bool, typer.Option("--host", help="Write host.toml instead: the lab host's cluster size and published ports.")
    ] = False,
) -> None:
    """Write a commented bonsai.toml (the lab) or host.toml (the lab host) with every default, to edit.

    Creates the lab home if needed, and never overwrites a file.
    """
    home = lab_of(ctx).location.home
    path = host_config.write_starter(home) if host else lab_config.write_starter(home)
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
    table = report.table("setting", "value", "from", "applied by")
    for key, value, set_in_file in lab_config.settings(config):
        table.add_row(key, value, "file" if set_in_file else Text("default", style="dim"), lab_config.applied_by(key))
    report.show(table)
    undeclared = undeclared_downloads(lab)
    if undeclared:
        report.note(
            f"Ollama also has {', '.join(undeclared)} on disk, from model groups no longer declared. "
            "They stay until `llm-bonsai teardown`."
        )
    if facts is not None and facts.publish is not None:
        warning = domain_warning(Access(config.ports, facts.publish))
        if warning:
            report.line(("warning: ", "bold yellow"), warning)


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
                "In yellow, what the cluster runs differs from host.toml. `setup cluster` records a new domain; "
                "the size and ports apply to a new cluster only (`teardown --cluster`, then `setup cluster`)."
            )
    if unreadable is not None:
        report.note(f"Couldn't read what the lab host runs: {unreadable}")
    elif facts is None:
        report.note(
            "The cluster has no record of its lab host yet: `llm-bonsai setup cluster` on the lab host adds it."
        )
    return facts


@app.command("export")
def export(
    ctx: typer.Context,
    directory: Annotated[Path, typer.Argument(help="A new or empty directory to write the lab home into.")],
) -> None:
    """With network exposure: write a lab home for a workstation, so the CLI there drives this lab.

    Run it right after `setup cluster`: the workstation then runs `setup all` itself. The lab home holds a
    kubeconfig with the cluster's admin certificate, plus whichever of .env, the lab config, the CA and the
    eval suites this lab home has. That certificate can't be revoked short of a new cluster, so copy it only
    to machines you'd trust with the lab.
    """
    written = export_home(lab_of(ctx), directory)
    report.line(("wrote ", "bold green"), f"{directory}: {', '.join(written)}")
    report.note(
        "On the other machine, make it the lab home: "
        f"`mkdir -p ~/.config && scp -r <lab host>:{directory.resolve()} ~/.config/llm-bonsai` "
        "(where it has none yet), "
        "then there `llm-bonsai setup all`, or `llm-bonsai status` if the lab is already set up."
    )
