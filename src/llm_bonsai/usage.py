"""`llm-bonsai usage`: requests, tokens and spend over UTC days, by team and member, end user or model group.

Read from the gateway's daily activity (Postgres), which keeps deleted teams and keys: their history
stays, under the alias their keys reveal. Spend is written in batches, so the last few seconds may
be missing.
"""

import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum

from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import PROBE_TEAMS
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.errors import LabError
from llm_bonsai.models import MASTER_KEY_USER, DailyActivity, KeyMetadata, Metrics

UNASSIGNED = "Unassigned"  # LiteLLM's entity for keys in no team, such as the master key


class By(StrEnum):
    member = "member"
    end_user = "end-user"
    model = "model"


@dataclass(frozen=True)
class Row:
    label: str
    metrics: Metrics
    note: str = ""
    keys: tuple["Row", ...] = field(default=())


def window(days: int | None, since: date | None, until: date | None, today: date) -> tuple[date, date]:
    """The UTC days to report, both ends included: the last `days` up to today, or since..until."""
    if days is not None and since is not None:
        raise LabError("pass --days or --since, not both")
    if until is not None and since is None:
        raise LabError("--until needs --since")
    if since is not None:
        end = until or today
        if since > end:
            raise LabError(f"--since {since} is after --until {end}")
        return since, end
    count = 7 if days is None else days
    if count < 1:
        raise LabError("--days must be at least 1")
    return today - timedelta(days=count - 1), today


def key_label(team_alias: str | None, key: KeyMetadata) -> str:
    """Who a key belongs to: a member, the team key, the master key, or anything else by its alias."""
    deleted = "" if key.key_exists else " (deleted)"
    if key.user_id == MASTER_KEY_USER and key.key_alias is None:
        return "master key"
    if key.user_id:
        return f"{key.user_id}{deleted}"
    if team_alias is not None and key.key_alias == f"{team_alias}-key":
        return f"team key{deleted}"
    if not key.key_exists:
        return "deleted keys"  # the probes' throwaway keys, mostly
    return f"{key.key_alias or 'unnamed key'} (unknown key)"


def alias_from_keys(keys: Iterable[KeyMetadata]) -> str | None:
    """A deleted team's alias, as its keys spell it: search/alice → search, search-key → search."""
    for key in keys:
        if key.user_id and "/" in key.user_id:
            return key.user_id.split("/", 1)[0]
        if key.key_alias and key.key_alias.endswith("-key"):
            return key.key_alias.removesuffix("-key")
    return None


def by_team(days: Sequence[DailyActivity], configured: set[str]) -> list[Row]:
    """A row per team, with its keys under it, most spend first."""
    totals: dict[str, Metrics] = defaultdict(Metrics)
    aliases: dict[str, str] = {}
    key_totals: dict[str, dict[str, Metrics]] = defaultdict(lambda: defaultdict(Metrics))
    key_meta: dict[str, dict[str, KeyMetadata]] = defaultdict(dict)
    for day in days:
        for team_id, activity in day.breakdown.entities.items():
            totals[team_id] += activity.metrics
            alias = activity.metadata.get("team_alias")
            if isinstance(alias, str):
                aliases[team_id] = alias
            for key, used in activity.api_key_breakdown.items():
                key_totals[team_id][key] += used.metrics
                key_meta[team_id][key] = used.metadata
    rows: list[Row] = []
    for team_id, metrics in totals.items():
        alias = aliases.get(team_id)
        if team_id == UNASSIGNED:
            label, note = "no team", ""
        elif alias is None:  # the team is gone; its daily rows stay
            alias = alias_from_keys(key_meta[team_id].values())
            label, note = alias or team_id[:8], "deleted team"
        else:
            label = alias
            note = "probe team" if alias in PROBE_TEAMS else "" if alias in configured else "not in the lab config"
        keys: dict[str, Metrics] = defaultdict(Metrics)
        for key, key_metrics in key_totals[team_id].items():
            keys[key_label(alias, key_meta[team_id][key])] += key_metrics
        rows.append(Row(label, metrics, note, tuple(Row(name, m) for name, m in most_spent(keys))))
    return sorted(rows, key=spent, reverse=True)


def by_end_user(days: Sequence[DailyActivity], team_aliases: dict[str, str]) -> list[Row]:
    """A row per end user (the request's `user`), noting the teams of the keys it came through."""
    totals: dict[str, Metrics] = defaultdict(Metrics)
    teams: dict[str, set[str]] = defaultdict(set)
    for day in days:
        for end_user, activity in day.breakdown.entities.items():
            totals[end_user] += activity.metrics
            for used in activity.api_key_breakdown.values():
                team_id = used.metadata.team_id
                teams[end_user].add(team_aliases.get(team_id, "deleted team") if team_id else "no team")
    return [Row(name, metrics, ", ".join(sorted(teams[name]))) for name, metrics in most_spent(totals)]


def by_model(days: Sequence[DailyActivity]) -> list[Row]:
    totals: dict[str, Metrics] = defaultdict(Metrics)
    for day in days:
        for group, activity in day.breakdown.model_groups.items():
            totals[group] += activity.metrics
    return [Row(name, metrics) for name, metrics in most_spent(totals)]


def spent(row: Row) -> tuple[float, int]:
    return row.metrics.spend, row.metrics.api_requests


def most_spent(totals: dict[str, Metrics]) -> list[tuple[str, Metrics]]:
    return sorted(totals.items(), key=lambda item: (item[1].spend, item[1].api_requests), reverse=True)


def dollars(spend: float) -> str:
    if spend == 0:
        return "$0"
    return f"${spend:.2f}" if spend >= 1 else f"${spend:.4f}"


def as_json(rows: Sequence[Row]) -> list[dict[str, object]]:
    def one(row: Row) -> dict[str, object]:
        metrics = row.metrics.model_dump()
        metrics["spend"] = round(row.metrics.spend, 6)  # sums of floats: 1.4050999999999996
        found: dict[str, object] = {"name": row.label, **metrics}
        if row.note:
            found["note"] = row.note
        if row.keys:
            found["keys"] = [one(key) for key in row.keys]
        return found

    return [one(row) for row in rows]


def show(rows: Sequence[Row], first_column: str, start: date, end: date) -> None:
    table = report.table(
        report.fixed(first_column),
        report.right("requests"),
        report.right("failed"),
        report.right("in"),
        report.right("out"),
        report.right("spend"),
        title=f"UTC {start}" + ("" if start == end else f" to {end}"),
        caption="in / out: prompt and completion tokens; spend in the model groups' made-up prices",
    )

    def add(row: Row, indent: str = "") -> None:
        name = Text(f"{indent}{row.label}", style="" if indent else "bold")
        if row.note:
            name.append(f" ({row.note})", style="dim")
        m = row.metrics
        failed = Text(str(m.failed_requests), style="red" if m.failed_requests else "")
        table.add_row(
            name, str(m.api_requests), failed, str(m.prompt_tokens), str(m.completion_tokens), dollars(m.spend)
        )

    for row in rows:
        add(row)
        for key in row.keys:
            add(key, "  ")
    total = sum((row.metrics for row in rows), Metrics())
    table.add_section()
    add(Row("total", total))
    report.show(table)


def run(
    admin: GatewayAdmin,
    configured: set[str],
    by: By,
    team: str | None,
    days: int | None,
    since: date | None,
    until: date | None,
    as_json_output: bool,
) -> None:
    start, end = window(days, since, until, datetime.now(UTC).date())
    teams = admin.teams()
    team_ids: list[str] = []
    if team is not None:
        found = next((t for t in teams if t.team_alias == team), None)
        if found is None:
            raise LabError(
                f"no team {team!r} on the gateway; it has {', '.join(sorted(a for t in teams if (a := t.team_alias)))}"
            )
        team_ids = [found.team_id]
    if by is By.end_user:
        aliases = {t.team_id: t.team_alias for t in teams if t.team_alias}
        rows = by_end_user(admin.daily_activity("customer", start, end, team_ids), aliases)
        first_column = "end user"
    elif by is By.model:
        rows = by_model(admin.daily_activity("team", start, end, team_ids))
        first_column = "model group"
    else:
        rows = by_team(admin.daily_activity("team", start, end, team_ids), configured)
        first_column = "team / key"
    if as_json_output:
        document = {"start": start.isoformat(), "end": end.isoformat(), "by": by.value, "rows": as_json(rows)}
        print(json.dumps(document, indent=2))
        return
    if not rows:
        report.note(f"No requests between {start} and {end} (UTC).")
        return
    show(rows, first_column, start, end)
    if by is By.end_user:
        report.note("Each end user is listed under the teams of the keys they used, as those teams are named now.")
