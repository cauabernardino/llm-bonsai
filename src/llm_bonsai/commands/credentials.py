"""`llm-bonsai credentials`: the lab's passwords and keys, kept in one Secret in the cluster."""

import sys
from pathlib import Path
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.clients.credentials import WHERE
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.config import env

app = typer.Typer(
    rich_markup_mode="markdown",
    help=f"The lab's passwords and keys, in the Secret {WHERE}: every machine that drives the lab shares them.",
    no_args_is_help=True,
)


@app.command("show")
def show(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Argument(help="A credential, such as LITELLM_MASTER_KEY.")] = None,
) -> None:
    """Print a credential's value, alone on its line, for `$(…)`; without a name, list them all (names only)."""
    credentials = lab_of(ctx).credentials
    if name is not None:
        sys.stdout.write(credentials.get(name) + "\n")
        return
    names = sorted(credentials.all())
    if not names:
        report.note(
            f"No credentials in {WHERE} yet: `llm-bonsai setup secrets` generates them for a new lab, and "
            "`llm-bonsai credentials import FILE` restores a backup."
        )
        return
    for found in names:
        report.console.print(found, soft_wrap=True)


@app.command("import")
def import_command(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="A .env file, such as one `credentials backup` wrote.")],
) -> None:
    """Restore credentials from a backup: adds the ones the lab lacks, and refuses any that would replace a
    different value."""
    lab = lab_of(ctx)
    added = lab.credentials.add_new(env.read(file))
    where = f"{WHERE}{on_lab_host(lab)}"
    if added:
        report.line(("imported ", "bold green"), f"{', '.join(added)} into {where}")
    else:
        report.line(("nothing new ", "bold"), f"to import into {where}: it holds every value already")


@app.command("backup")
def backup(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="A new file to write them to, readable by you only.")],
) -> None:
    """Write every credential to a new .env file: `teardown --cluster` deletes them with the cluster, and
    `credentials import FILE` puts them back."""
    lab = lab_of(ctx)
    values = lab.credentials.all()
    env.write(file, values)
    report.line(("wrote ", "bold green"), f"{len(values)} credentials from {WHERE}{on_lab_host(lab)} to {file}")
