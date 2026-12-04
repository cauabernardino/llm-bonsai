"""`llm-bonsai status`: the node and each piece of the platform, with the memory each uses against its limit."""

from collections.abc import Sequence

import typer
from rich.text import Text

from llm_bonsai import __version__, report
from llm_bonsai.clients.kube import Kube
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config.host_config import read_facts
from llm_bonsai.core.install import applied
from llm_bonsai.core.remote import describe_lab_host
from llm_bonsai.core.status import GIB, ComponentStatus, capacity_note, gib, quantity, snapshot
from llm_bonsai.models.kube import Node, NodeMetrics

NEAR_LIMIT = 0.9  # memory use worth a second look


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


def show(kube: Kube) -> bool:
    """Print the status; whether every node and required component is ready."""
    found = snapshot(kube)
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
    problems = found.problems()
    if not problems:
        report.line(("✓ ", "bold green"), "the node and every installed component are ready")
        return True
    report.line(("✗ not ready: ", "bold red"), ", ".join(problems))
    return False


def command(ctx: typer.Context) -> None:
    """Show the node and each piece of the platform: pods ready, restarts, memory used. Read-only, kubectl only.

    Exits with 1 when the node or a required piece isn't ready. Whether the gateway answers requests is
    `probe smoke`'s job.
    """
    if not show(lab_of(ctx).kube):
        raise typer.Exit(code=1)
