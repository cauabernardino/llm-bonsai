"""`llm-bonsai debug`: gather what a bug report about the platform needs."""

from pathlib import Path
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.core import debug
from llm_bonsai.errors import LabError

app = typer.Typer(help="Gather what a bug report about the platform needs.", no_args_is_help=True)


@app.command("bundle")
def bundle(
    ctx: typer.Context,
    file: Annotated[
        Path, typer.Argument(help="The tarball to write, such as llm-bonsai-debug.tgz.", show_default=False)
    ],
) -> None:
    """Gather the platform's workloads, events, logs, Helm releases, what `apply` recorded and the versions into
    one tarball, readable by you only. No Secrets go in, nor ConfigMaps but llm-bonsai's own records, and
    environment values are redacted; the logs are the components' own output, so read them before you share it."""
    if file.exists():
        raise LabError(f"{file} already exists: name another file, or remove it first")
    if not file.parent.is_dir():  # before minutes of gathering, not after
        raise LabError(f"{file.parent} isn't a folder: name a file in one that exists")
    lab = lab_of(ctx)
    kube = lab.kube
    kube.require_context()
    report.progress(f"gathering the platform{on_lab_host(lab)}…")
    found = debug.gather(kube, on_namespace=lambda namespace: report.progress(f"reading {namespace}…"))
    debug.write(found, file)
    unread = f"; {len(found.errors)} things couldn't be read, listed in errors.txt" if found.errors else ""
    report.line(("✓ ", "bold green"), f"{file}: {len(found.files)} files{unread}")
    report.note("Read its logs before you share it: they're the components' own output.")
