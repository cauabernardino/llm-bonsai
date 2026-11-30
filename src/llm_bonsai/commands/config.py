"""`llm-bonsai config`: write a starter bonsai.toml, and show the effective lab config."""

import sys
from enum import StrEnum
from typing import Annotated

import tomli_w
import typer
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config import lab_config
from llm_bonsai.core.ollama import undeclared_downloads
from llm_bonsai.core.pages import domain_warning

app = typer.Typer(
    rich_markup_mode="markdown",
    help="The lab config, bonsai.toml in the lab home: domain, ports, model groups, Ollama's memory and teams.",
    no_args_is_help=True,
)


class ShowFormat(StrEnum):
    table = "table"
    toml = "toml"


@app.command("init")
def init(ctx: typer.Context) -> None:
    """Write a commented bonsai.toml with every default, to edit. Never overwrites one."""
    path = lab_config.write_starter(lab_of(ctx).location.home)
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
    warning = domain_warning(config.access.domain)
    if warning:
        report.line(("warning: ", "bold yellow"), warning)
