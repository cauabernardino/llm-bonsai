"""`llm-bonsai models`: the models Ollama keeps on disk and in memory, against the model groups that use them."""

from datetime import UTC, datetime
from typing import Annotated

import typer
from rich.progress import BarColumn, DownloadColumn, Progress, TaskID, TextColumn, TransferSpeedColumn
from rich.table import Table
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients import registry
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.core import ollama
from llm_bonsai.errors import LabError

app = typer.Typer(help="The models Ollama keeps on disk and in memory.", no_args_is_help=True)

MODEL = Annotated[str, typer.Argument(help="An Ollama model, such as qwen2.5:1.5b.", show_default=False)]


def size(amount: float) -> str:
    return f"{amount / 2**30:.1f} GiB" if amount >= 2**30 else f"{amount / 2**20:.0f} MiB"


@app.command("ls")
def ls(ctx: typer.Context) -> None:
    """The models Ollama has on disk, the model groups that use each, and how full its volume is."""
    lab = lab_of(ctx)
    local = ollama.local_models(lab.kube)
    table = report.table(report.fixed("model"), report.right("on disk"), report.prose("model groups"))
    for download in ollama.downloads(lab.config, local):
        groups = (
            Text(", ".join(download.groups))
            if download.groups
            else Text("none: `llm-bonsai models rm` frees its space", style="yellow")
        )
        table.add_row(download.model.name, size(download.model.size), groups)
    report.show(table)
    used = sum(model.size for model in local)
    volume = ollama.volume_bytes(lab.kube)
    report.note(f"{size(used)} on disk" + (f", of the volume's {size(volume)}." if volume else "."))
    for model in ollama.missing(lab.config, local):
        report.warning(f"the lab config's {', '.join(ollama.users(lab.config, model))} need {model}, which Ollama "
                       "doesn't have: `llm-bonsai apply` pulls it")  # fmt: skip


@app.command("ps")
def ps(ctx: typer.Context) -> None:
    """The models Ollama holds in memory now, how much each takes, and when it unloads them."""
    loaded = ollama.loaded_models(lab_of(ctx).kube)
    if not loaded:
        report.note("No model is loaded: the next request to one loads it, which takes a few seconds.")
        return
    now = datetime.now(UTC)
    table = report.table(report.fixed("model"), report.right("memory"), report.right("context"), "unloads")
    for model in loaded:
        until = "–" if model.expires_at is None else unloads(model.expires_at, now)
        context = f"{model.context_length:,}" if model.context_length else "–"
        table.add_row(model.name, size(model.size), context, until)
    report.show(table)
    report.note("Memory includes each model's KV cache: its context, times OLLAMA_NUM_PARALLEL for a chat model.")


def unloads(when: datetime, now: datetime) -> str:
    hours = (when - now).total_seconds() / 3600
    return f"in {hours:.0f} h" if hours >= 1 else f"in {max(0, hours * 60):.0f} min"


def fit_of(lab: Lab, model: str) -> ollama.Fit:
    """What a model weighs, from Ollama's registry, against Ollama's volume and memory now."""
    found = registry.manifest(model)
    local, loaded = ollama.local_models(lab.kube), ollama.loaded_models(lab.kube)
    facts = lab.host_facts
    cluster = facts.cluster.memory_gib * 2**30 if facts else None
    volume = ollama.volume_bytes(lab.kube)
    return ollama.fit(found, model, local, loaded, volume, lab.config.ollama.memory_limit, cluster)


@app.command("show")
def show(ctx: typer.Context, model: MODEL) -> None:
    """Whether a model would fit before you pull it: its download against the room on Ollama's volume, and its memory
    loaded against Ollama's limit. Looked up in Ollama's registry from this machine; https://ollama.com/library is
    where to browse for one."""
    lab = lab_of(ctx)
    found = fit_of(lab, model)
    report.line((model, "bold"), f" · {', '.join(ollama.users(lab.config, model)) or 'no model group uses it'}")
    if found.on_disk:
        disk = Text("Ollama has it already", style="green")
    elif found.fits_volume is None:
        disk = Text("the volume's size couldn't be read")
    elif found.fits_volume:
        disk = Text(f"fits: {size(found.volume_free or 0)} free on Ollama's volume", style="green")
    else:
        disk = Text(f"doesn't fit: {size(found.volume_free or 0)} free on Ollama's volume", style="bold red")
    if found.too_big:
        memory = Text(
            f"more than the cluster's {size(found.cluster_memory or 0)} altogether: too big for this platform",
            style="bold red",
        )
    elif found.limit_needed is None:
        memory = Text(f"fits: {size(found.memory_left)} left of Ollama's {size(found.memory_limit)}", style="green")
    else:
        memory = Text(
            f"{size(found.memory_left)} left of Ollama's {size(found.memory_limit)}: to keep it loaded next to "
            f'the models loaded now, [ollama] memory_limit = "{found.limit_needed}"',
            style="yellow",
        )
    rows = Table.grid(padding=(0, 2))
    rows.add_column(style="bold", no_wrap=True)
    rows.add_column(justify="right", no_wrap=True)
    rows.add_column()
    rows.add_row("download", size(found.download), disk)
    rows.add_row("loaded", f"~{size(found.loaded_estimate)}", memory)
    report.show(rows)
    report.note(
        f"Loaded is an estimate: its weights × {ollama.LOADED_PER_WEIGHT}, as measured for this platform's default "
        "models with a 4096-token context. `models pull` downloads it, and `models ps` then shows what it takes."
    )


@app.command("pull")
def pull(ctx: typer.Context, model: MODEL) -> None:
    """Download a model into Ollama, once Ollama's registry says it fits the volume. A model group serves it only
    once the lab config names it: `apply` then pulls what it needs by itself."""
    lab = lab_of(ctx)
    found = fit_of(lab, model)
    if found.fits_volume is False:
        raise LabError(
            f"{model} is a {size(found.download)} download, and Ollama's volume has {size(found.volume_free or 0)} "
            "free: `llm-bonsai models ls` shows what no model group uses, and `models rm` deletes it"
        )
    report.progress(f"pulling {model} into Ollama{on_lab_host(lab)}…")
    layers: dict[str, TaskID] = {}
    status = ""
    columns = (TextColumn("{task.description}"), BarColumn(), DownloadColumn(), TransferSpeedColumn())
    with Progress(*columns, console=report.err_console, transient=True) as bars:
        for step in lab.ollama.pull(model):
            if step.digest and step.total:
                if step.digest not in layers:
                    layers[step.digest] = bars.add_task(step.digest.removeprefix("sha256:")[:12], total=step.total)
                bars.update(layers[step.digest], completed=step.completed or 0)
            elif step.status != status:
                status = step.status
                bars.console.print(status, style="dim")
    report.line(("✓ ", "bold green"), f"{model} is on disk")
    if not ollama.users(lab.config, model):
        report.note(f"No model group uses {model} yet: add one to bonsai.toml and `llm-bonsai apply` to serve it.")


@app.command("rm")
def rm(
    ctx: typer.Context,
    model: MODEL,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Delete without asking.")] = False,
) -> None:
    """Delete a model from Ollama's disk, unloading it first if it's in memory. One a model group still uses is
    refused: `apply` would pull it again."""
    lab = lab_of(ctx)
    using = ollama.users(lab.config, model)
    if using:
        raise LabError(
            f"{', '.join(using)} use {model}: remove {'that group' if len(using) == 1 else 'those groups'} from "
            "bonsai.toml and `llm-bonsai apply` first"
        )
    where = on_lab_host(lab)
    if not yes:
        typer.confirm(f"Delete {model} from Ollama{where}? `models pull` downloads it again.", abort=True)
    if ollama.is_loaded(lab.kube, model):
        lab.ollama.unload(model)  # deleting it alone leaves it in memory until its keep-alive runs out
    lab.ollama.delete(model)
    report.line(("✓ ", "bold green"), f"deleted {model} from Ollama{where}")
