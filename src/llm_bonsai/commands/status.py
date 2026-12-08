"""`llm-bonsai status`: the node and each piece of the platform, with the memory each uses against its limit, why
one isn't ready, and on request whether each model group answers."""

import json
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

import typer
from rich.text import Text

from llm_bonsai import __version__, report
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config.host_config import read_facts
from llm_bonsai.core.install import applied
from llm_bonsai.core.remote import describe_lab_host
from llm_bonsai.core.status import (
    GIB,
    ComponentStatus,
    ModelHealth,
    Snapshot,
    capacity_note,
    check_models,
    document,
    gib,
    model_problems,
    quantity,
    snapshot,
)
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Node, NodeMetrics, Reason
from llm_bonsai.models.ollama import LoadedModel

NEAR_LIMIT = 0.9  # memory use worth a second look
WATCH_EVERY_S = 5


class StatusFormat(StrEnum):
    table = "table"
    json = "json"


def memory_cells(status: ComponentStatus) -> tuple[str, Text]:
    """Memory used against the limit, in the limit's unit (MiB below 1 GiB), and the share of it used."""
    used, limit = status.memory_used, status.memory_limit
    if limit is None:
        if used is None:
            return "–", Text("")
        return (f"{gib(used)} GiB" if used >= GIB else f"{used / 2**20:.0f} MiB") + ", no limit", Text("")
    unit, size, digits = ("GiB", GIB, 1) if limit >= GIB else ("MiB", 2**20, 0)
    if used is None:
        return f"? / {limit / size:.{digits}f} {unit}", Text("")
    share = used / limit
    shown = f"{used / size:.{digits}f} / {limit / size:.{digits}f} {unit}"
    return shown, Text(f"{share:.0%}", style="bold yellow" if share >= NEAR_LIMIT else "")


def memory_total(statuses: Sequence[ComponentStatus]) -> str:
    total = gib(sum(status.memory_used or 0 for status in statuses))
    unmeasured = [s.component.name for s in statuses if s.pods and s.memory_used is None]
    if not unmeasured:
        return f"The platform's pods use {total} GiB in all."
    # metrics-server samples about once a minute, so a new pod has no figure yet.
    missing = ", ".join(unmeasured)
    return f"The platform's pods use {total} GiB, not counting {missing}: metrics-server hasn't measured them yet."


def applied_by_line(stamp: str | None) -> str:
    if stamp is None:
        return "no version recorded: not applied yet, or by an llm-bonsai that didn't record one"
    if applied.newer_than_this(stamp):
        return f"llm-bonsai {stamp}, newer than this one ({__version__}): `uv tool upgrade llm-bonsai`"
    return f"llm-bonsai {stamp}" + ("" if stamp == __version__ else f" (this one is {__version__})")


def node_line(node: Node, metrics: NodeMetrics | None) -> list[str | tuple[str, str]]:
    state: tuple[str, str] = ("Ready", "green") if node.ready else ("not Ready", "bold red")
    cpu = memory = None
    if metrics is not None:
        cpu, memory = quantity(metrics.usage.get("cpu")), quantity(metrics.usage.get("memory"))
    if cpu is None or memory is None:
        use = "no usage: metrics-server isn't answering"
    else:
        use = f"in use: CPU {cpu:.1f} cores, memory {gib(memory)} GiB"
    return [("node ", "bold"), f"{node.metadata.name} ", state, f" · {use}"]


def ago(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "at an unknown time"
    seconds = max(0, int((now - when).total_seconds()))
    if seconds < 120:
        return f"{seconds} s ago"
    if seconds < 7200:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago" if seconds < 172800 else f"{seconds // 86400} days ago"


def exit_line(ended: Reason, now: datetime) -> str:
    code = f", exit code {ended.exit_code}" if ended.exit_code is not None else ""
    return f"last exit: {ended.reason or 'terminated'}{code}, {ago(ended.finished_at, now)}"


def why(status: ComponentStatus, now: datetime) -> None:
    """What Kubernetes says about a component that isn't ready: how its container last ended, the latest
    warnings about its pods, and where its logs are."""
    report.line((f"{status.component.name}: ", "bold red"), f"{status.ready}/{len(status.pods)} ready, "
                f"{status.why_not_ready()}")  # fmt: skip
    if status.last_exit is not None:
        report.line("  ", exit_line(status.last_exit, now))
    for event in status.warnings:
        times = f" ×{event.times}" if event.times and event.times > 1 else ""
        report.line("  ", (f"{event.reason}{times}", "yellow"), f", {ago(event.seen, now)}: {event.message}")
    command = f"llm-bonsai logs {status.component.slug}"
    if status.restarts:
        report.line(
            "  ", f"`{command}` shows what it prints; `{command} --previous`, what it printed before it last exited"
        )
    else:
        report.line("  ", f"`{command}` shows what it prints")


def show(kube: Kube, found: Snapshot, models: Sequence[ModelHealth] | None) -> bool:
    """Print the status; whether every node and required component is ready, and every model group asked answered."""
    facts = read_facts(kube.configmap_data)
    report.line(("context ", "bold"), kube.location.kube_context)
    report.line(("lab host ", "bold"), describe_lab_host(kube))
    report.line(("cluster ", "bold"), facts.describe() if facts else "not recorded; `llm-bonsai host up` records it")
    report.line(("applied by ", "bold"), applied_by_line(applied.applied_by(kube)))
    for node in found.nodes:
        report.line(*node_line(node, found.node_metrics.get(node.metadata.name)))
        note = capacity_note(node, facts.cluster) if facts else None
        if note:
            report.note(note)
    statuses = found.statuses
    table = report.table(
        report.fixed("component"),
        report.right("ready"),
        report.right("restarts"),
        report.right("memory"),
        report.right("used"),
    )
    namespace = None
    for status in statuses:
        component = status.component
        if component.namespace != namespace:
            namespace = component.namespace
            table.add_row(Text(namespace, style="bold"), "", "", "", "")
        name = f"  {component.name}"
        if not status.pods:
            required = component.required
            missing = Text("no pods", style="bold red") if required else Text("no pods (optional)", style="dim")
            table.add_row(name, "–", "–", missing, "")
            continue
        ready = Text(f"{status.ready}/{len(status.pods)}", style="" if status.healthy else "bold red")
        restarts = Text(str(status.restarts))
        if status.last_oom_killed:
            restarts.append(", last OOMKilled", style="bold yellow")
        table.add_row(name, ready, restarts, *memory_cells(status))
    report.show(table)
    if found.loaded is not None:
        report.note(loaded_line(found.loaded))
    report.note(
        memory_total(statuses)
        if found.measured
        else f"No memory use: metrics-server isn't answering (`{kube.command_line('top', 'pods', '-A')}` says why)."
    )
    for status in statuses:
        for pod in status.failed:
            report.note(
                f"{status.component.name} has a {pod.status.reason or 'Failed'} pod left over, which no longer runs: "
                f"`{kube.command_line('delete', 'pod', pod.name, namespace=pod.metadata.namespace)}` clears it."
            )
    if models is not None:
        show_models(models)
    now = datetime.now(UTC)
    for status in statuses:
        if status.pods and not status.healthy:
            why(status, now)
    problems = found.problems() + model_problems(models or ())
    if not problems:
        asked = " and every model group asked answers" if models else ""
        report.line(("✓ ", "bold green"), f"the node and every installed component are ready{asked}")
        return True
    report.line(("✗ not ready: ", "bold red"), ", ".join(problems))
    return False


def loaded_line(loaded: Sequence[LoadedModel]) -> str:
    if not loaded:
        return "Ollama has no model loaded: the next request to one loads it first."
    on_gpu = any(model.size_vram for model in loaded)  # then a model with none of it there says so too
    each = [
        f"{model.name} ({model.size / GIB:.1f} GiB"
        + (f", {model.size_vram / model.size:.0%} on the GPU" if on_gpu and model.size else "")
        + (f", {model.context_length:,}-token context)" if model.context_length else ")")
        for model in loaded
    ]
    return f"Ollama has loaded {', '.join(each)}."


def show_models(models: Sequence[ModelHealth]) -> None:
    table = report.table(report.fixed("model group"), report.prose("answers"))
    for model in models:
        if not model.asked:
            table.add_row(model.group, Text("not asked: a provider's group, and asking spends money", style="dim"))
        elif model.healthy:
            table.add_row(model.group, Text("yes", style="green"))
        else:
            table.add_row(model.group, Text(f"no: {model.errors[0]}", style="bold red"))
    report.show(table)
    report.note("Each answer is a real request through the gateway, traced in Langfuse with the tag "
                "litellm-internal-health-check.")  # fmt: skip


def gather(lab: Lab, models: bool) -> tuple[Snapshot, list[ModelHealth] | None]:
    found = snapshot(lab.kube)
    return found, check_models(lab.gateway, lab.config) if models else None


def watch(lab: Lab) -> None:
    """Show the status every few seconds until Ctrl-C. An error, such as the lab host rebooting, is shown and
    the next round tries again."""
    try:
        while True:
            try:
                found: Snapshot | LabError = snapshot(lab.kube)
            except LabError as error:
                found = error
            report.console.clear()  # after the slow part, so the screen isn't blank while kubectl answers
            report.line(("every ", "dim"), (f"{WATCH_EVERY_S} s, Ctrl-C stops · {datetime.now():%H:%M:%S}", "dim"))
            if isinstance(found, LabError):
                report.error(str(found))
            else:
                show(lab.kube, found, None)
            time.sleep(WATCH_EVERY_S)
    except KeyboardInterrupt:
        return


def command(
    ctx: typer.Context,
    models: Annotated[
        bool,
        typer.Option(
            "--models",
            help="Also ask each Ollama model group, through the gateway, whether it answers: a real request each, "
            "traced in Langfuse. A provider's group isn't asked, since that spends money.",
        ),
    ] = False,
    fmt: Annotated[
        StatusFormat, typer.Option("--format", help="table, or json: the same facts, for a script.")
    ] = StatusFormat.table,
    watch_: Annotated[
        bool, typer.Option("--watch", help=f"Show it again every {WATCH_EVERY_S} s until Ctrl-C.")
    ] = False,
) -> None:
    """Show the node and each piece of the platform: pods ready, restarts, memory used, and for one that isn't
    ready, how its container last ended and the latest warnings about it. Read-only, kubectl only.

    Exits with 1 when the node or a required piece isn't ready, or with --models a model group doesn't answer.
    Whether the gateway answers requests end to end is `probe smoke`'s job.
    """
    lab = lab_of(ctx)
    if watch_:
        if models or fmt is StatusFormat.json:
            raise typer.BadParameter("--watch shows the table only, without --models: each round would ask the models")
        watch(lab)
        return
    found, health = gather(lab, models)
    if fmt is StatusFormat.json:
        context = {"context": lab.kube.location.kube_context, "applied_by": applied.applied_by(lab.kube)}
        doc = context | document(found, health)
        print(json.dumps(doc, indent=2))
        ready = bool(doc["ready"])
    else:
        ready = show(lab.kube, found, health)
    if not ready:
        raise typer.Exit(code=1)
