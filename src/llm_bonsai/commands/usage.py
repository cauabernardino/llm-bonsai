"""`llm-bonsai usage`: the gateway's requests, tokens and spend over UTC days, as a table or JSON."""

import json
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Annotated

import typer
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.commands.context import lab_of
from llm_bonsai.core.usage import (
    MAX_RANGE_DAYS,
    By,
    Row,
    Usage,
    document,
    query,
    requests_without_user,
    today_utc,
    total,
)
from llm_bonsai.models.usage import SpendMetrics


def window(days: int | None, since: date | None, until: date | None, today: date) -> tuple[date, date]:
    """The UTC days to report, both ends included: the last `days` up to today, or since..until.

    Impossible combinations are usage errors (exit 2), refused before the gateway is asked.
    """
    if days is not None and since is not None:
        raise typer.BadParameter("pass --days or --since, not both")
    if until is not None and since is None:
        raise typer.BadParameter("--until needs --since")
    if since is not None:
        end = until or today
        if since > end:
            raise typer.BadParameter(f"--since {since} is after {'--until ' + str(end) if until else 'today (UTC)'}")
        start = since
    else:
        count = 7 if days is None else days
        start, end = today - timedelta(days=count - 1), today
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise typer.BadParameter(f"the gateway reports at most {MAX_RANGE_DAYS} days at once; split the range")
    return start, end


def dollars(spend: float) -> str:
    if spend == 0:
        return "$0"
    if abs(spend) < 5e-5:  # a provider's real prices: a short request costs a few hundred-thousandths
        return "<$0.0001"
    return f"${spend:.2f}" if spend >= 1 else f"${spend:.4f}"


def hidden_note(hidden: dict[str, SpendMetrics]) -> str | None:
    """What the scope left out, and the flag that brings it back."""
    parts: list[str] = []
    for reason, what, flag in (
        ("probe", "the probe teams and the master key", "--include-probe"),
        ("deleted", "deleted teams and keys", "--include-deleted"),
    ):
        left_out = hidden.get(reason)
        if left_out:
            parts.append(f"{left_out.api_requests} requests ({dollars(left_out.spend)}) from {what} ({flag})")
    return f"Not shown: {'; '.join(parts)}." if parts else None


def print_table(rows: Sequence[Row], by: By, start: date, end: date) -> None:
    """The rows as a table. Numbers never wrap or shrink; an end user's teams get a column of their own,
    which wraps instead."""
    first = {By.member: "team / key", By.end_user: "end user", By.model: "model group"}[by]
    numbers = [report.right(name) for name in ("requests", "failed", "in", "out", "spend")]
    teams_column = [report.prose("teams")] if by is By.end_user else []
    table = report.table(
        report.fixed(first),
        *numbers,
        *teams_column,
        title=f"UTC {start}" + ("" if start == end else f" to {end}"),
        caption=(
            "in / out: prompt and completion tokens; spend at the lab config's made-up prices for Ollama's model "
            "groups, LiteLLM's real ones for a provider's"
        ),
    )

    def add(row: Row, indent: str = "") -> None:
        name = Text(f"{indent}{row.label}", style="" if indent else "bold")
        if row.note and not teams_column:
            name.append(f" ({row.note})", style="dim")
        m = row.metrics
        failed = Text(str(m.failed_requests), style="red" if m.failed_requests else "")
        cells: list[str | Text] = [
            str(m.api_requests),
            failed,
            str(m.prompt_tokens),
            str(m.completion_tokens),
            dollars(m.spend),
        ]
        table.add_row(name, *cells, *([row.note] if teams_column else []))

    for row in rows:
        add(row)
        for key in row.keys:
            add(key, "  ")
    table.add_section()
    add(Row("total with a user" if by is By.end_user else "total", total(rows)))
    report.show(table)


class UsageFormat(StrEnum):
    table = "table"
    json = "json"


DAY = "YYYY-MM-DD"


def command(
    ctx: typer.Context,
    by: Annotated[
        By,
        typer.Option(help="member: each team with its keys. end-user: the request's `user`. model: model groups."),
    ] = By.member,
    team: Annotated[
        str | None,
        typer.Option(
            help="Only this team (its alias; teams that still exist). With --by end-user: the end users of the "
            "keys now in that team."
        ),
    ] = None,
    days: Annotated[int | None, typer.Option(min=1, help="The last N UTC days, today included (default 7).")] = None,
    since: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"], metavar=DAY, help="First UTC day.")] = None,
    until: Annotated[
        datetime | None, typer.Option(formats=["%Y-%m-%d"], metavar=DAY, help="Last UTC day (default today).")
    ] = None,
    include_probe: Annotated[
        bool,
        typer.Option(
            "--include-probe",
            help="Also count the probes' traffic: the probe teams' keys (which `chat` uses without --as) "
            "and the master key.",
        ),
    ] = False,
    include_deleted: Annotated[
        bool,
        typer.Option("--include-deleted", help="Also count deleted teams and keys, whose history the gateway keeps."),
    ] = False,
    fmt: Annotated[
        UsageFormat,
        typer.Option("--format", help="table, or json: the same rows and what was left out, for a script."),
    ] = UsageFormat.table,
) -> None:
    """Requests, tokens and spend from the gateway, by team and member, end user or model group.

    Without the --include flags, the probes' traffic and deleted teams and keys are left out, and a note says
    how much. End users are listed under the teams of the keys they used, as those teams are named now.
    """
    lab = lab_of(ctx)
    start, end = window(days, since.date() if since else None, until.date() if until else None, today_utc())
    with lab.gateway.admin() as admin:
        found = query(
            admin,
            configured={team.alias for team in lab.config.teams},
            by=by,
            team=team,
            start=start,
            end=end,
            include_probe=include_probe,
            include_deleted=include_deleted,
        )
        if fmt is UsageFormat.json:
            print(json.dumps(document(found), indent=2))
            return
        print_usage(admin, found)


def print_usage(admin: GatewayAdmin, found: Usage) -> None:
    by, start, end = found.by, found.start, found.end
    if found.rows:
        print_table(found.rows, by, start, end)
    else:
        report.note(f"No requests to show between {start} and {end} (UTC).")
    note = hidden_note(found.hidden)
    if note:
        report.note(note)
    if found.rows and by is By.end_user:
        without_user, everything = requests_without_user(admin, found)
        if without_user:
            report.note(f"{without_user} of {everything} requests named no end user, so they aren't here.")
        report.note("Teams are those of the keys each end user used, as they are now; --team filters the same way.")
