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
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config import host_config, lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.core.ollama import undeclared_downloads
from llm_bonsai.core.pages import domain_warning
from llm_bonsai.core.remote import describe_lab_host, export_home
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab config, bonsai.toml in the lab home (access, model groups, Ollama's memory, teams), "
    "and lab homes for other machines.",
    no_args_is_help=True,
)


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
            "toml: the effective config as a current-version file.",
        ),
    ] = ShowFormat.table,
) -> None:
    """Print the effective lab config: the file's values, and the defaults for what it leaves out."""
    lab = lab_of(ctx)
    config = lab.config
    if fmt is ShowFormat.toml:
        # Not through rich, which would wrap long lines: this output is meant to be saved as a file.
        sys.stdout.write(tomli_w.dumps(lab_config.document(config)))
        return
    if config.path is None:
        source = (
            f"no {lab_config.FILE_NAME} in {lab.location.home}: built-in defaults (`llm-bonsai config init` writes one)"
        )
    else:
        source = str(config.path)
    report.line(("Lab config ", "bold"), source)
    with contextlib.suppress(LabError):  # no cluster or context yet: the config is still worth showing
        report.line(("Lab host ", "bold"), describe_lab_host(lab.kube))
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
    if lab.location.on_lab_host:
        host = lab.host_config
        source = (
            str(host.path) if host.path else f"no {host_config.FILE_NAME}: built-in defaults (`config init --host`)"
        )
        report.line(("Host config ", "bold"), f"{source}; {host.describe()}; applied by a new cluster")
    try:
        facts = lab.host_facts
    except LabError as error:
        # Without the cluster, what the lab host publishes is unknown: check the domain as local exposure.
        report.note(f"Couldn't read what the lab host runs: {error}")
        warning = domain_warning(Access.of(config.access, None))
        if warning:
            report.line(("warning: ", "bold yellow"), warning)
        return
    if facts is None:
        report.note(
            "The cluster has no record of its lab host yet: `llm-bonsai setup cluster` on the lab host adds it."
        )
    else:
        report.line(("Lab host runs ", "bold"), facts.describe())
    try:
        warning = domain_warning(lab.access)
    except LabError as error:
        warning = str(error)
    if warning:
        report.line(("warning: ", "bold yellow"), warning)


@app.command("export")
def export(
    ctx: typer.Context,
    directory: Annotated[Path, typer.Argument(help="A new or empty directory to write the lab home into.")],
) -> None:
    """With network exposure: write a lab home for another machine, so the CLI there drives this lab.

    It holds the lab's credentials, its lab config and eval suites, its CA, and a kubeconfig with the
    cluster's admin certificate. That certificate can't be revoked short of a new cluster, so copy it only
    to machines you'd trust with the lab.
    """
    written = export_home(lab_of(ctx), directory)
    report.line(("wrote ", "bold green"), f"{directory}: {', '.join(written)}")
    report.note(
        f"Copy it to the other machine (such as `scp -r {directory} other-host:`), then there: "
        f"`export LLM_BONSAI_HOME=~/{directory.name}` and `llm-bonsai status`."
    )
