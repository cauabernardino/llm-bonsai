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
from llm_bonsai.models.gateway import MASTER_KEY_USER
from llm_bonsai.models.usage import Activity, DailyActivity, KeyActivity, KeyMetadata, SpendMetrics

UNASSIGNED = "Unassigned"  # LiteLLM's entity for keys in no team, such as the master key
MAX_RANGE_DAYS = 401  # the gateway refuses a range whose ends are more than 400 days apart


class By(StrEnum):
    member = "member"
    end_user = "end-user"
    model = "model"


@dataclass(frozen=True)
class Row:
    label: str
    metrics: SpendMetrics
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
            raise LabError(f"--since {since} is after {'--until ' + str(end) if until else 'today (UTC)'}")
        start = since
    else:
        count = 7 if days is None else days
        if count < 1:
            raise LabError("--days must be at least 1")
        start, end = today - timedelta(days=count - 1), today
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise LabError(f"the gateway reports at most {MAX_RANGE_DAYS} days at once; split the range")
    return start, end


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
    """A deleted team's alias, as `setup teams` named its keys: search/alice → search, search-key → search."""
    for key in keys:
        if key.user_id and "/" in key.user_id:
            return key.user_id.split("/", 1)[0]
        if key.key_alias and key.key_alias.endswith("-key"):
            return key.key_alias.removesuffix("-key")
    return None


@dataclass
class Scope:
    """Which traffic to count. By default neither the probes' (their teams' keys and the master key,
    which only `probe smoke` sends requests with) nor deleted teams' and keys'. What's left out is
    tallied in `hidden`, so the output can say so."""

    live_teams: dict[str, str | None]  # the gateway's team ids, and their aliases
    include_probe: bool = False
    include_deleted: bool = False
    hidden: dict[str, SpendMetrics] = field(default_factory=lambda: defaultdict(SpendMetrics))

    def why_hidden(self, key: KeyMetadata) -> str | None:
        """ "probe" or "deleted" for a key whose traffic isn't counted; None to count it."""
        master = key.user_id == MASTER_KEY_USER and key.key_alias is None
        probe = master or (key.team_id is not None and self.live_teams.get(key.team_id) in PROBE_TEAMS)
        if probe and not self.include_probe:
            return "probe"
        deleted = not master and (
            not key.key_exists or (key.team_id is not None and key.team_id not in self.live_teams)
        )
        if deleted and not self.include_deleted:
            return "deleted"
        return None

    def counted(self, activity: Activity) -> tuple[SpendMetrics, dict[str, KeyActivity]]:
        """The activity's metrics without its hidden keys', and the keys that stay; tallies the rest."""
        kept: dict[str, KeyActivity] = {}
        left_out = SpendMetrics()
        for key, used in activity.api_key_breakdown.items():
            reason = self.why_hidden(used.metadata)
            if reason is None:
                kept[key] = used
            else:
                self.hidden[reason] += used.metrics
                left_out += used.metrics
        return activity.metrics - left_out, kept


def by_team(days: Sequence[DailyActivity], scope: Scope, configured: set[str]) -> list[Row]:
    """A row per team, with its keys under it, most spend first."""
    totals: dict[str, SpendMetrics] = defaultdict(SpendMetrics)
    aliases: dict[str, str] = {}
    key_totals: dict[str, dict[str, SpendMetrics]] = defaultdict(lambda: defaultdict(SpendMetrics))
    key_meta: dict[str, dict[str, KeyMetadata]] = defaultdict(dict)
    for day in days:
        for team_id, activity in day.breakdown.entities.items():
            metrics, kept = scope.counted(activity)
            totals[team_id] += metrics
            if activity.metadata.team_alias:
                aliases[team_id] = activity.metadata.team_alias
            for key, used in kept.items():
                key_totals[team_id][key] += used.metrics
                key_meta[team_id][key] = used.metadata
    rows: list[Row] = []
    for team_id, metrics in totals.items():
        if not metrics:
            continue  # all of it hidden
        alias = aliases.get(team_id)
        if team_id == UNASSIGNED:
            label, note = "no team", ""
        elif team_id not in scope.live_teams:  # its daily rows outlive it, without an alias
            alias = alias or alias_from_keys(key_meta[team_id].values())
            label, note = alias or team_id[:8], "deleted team"
        elif alias is None:
            label, note = team_id[:8], "no alias"
        else:
            label = alias
            note = "probe team" if alias in PROBE_TEAMS else "" if alias in configured else "not in the lab config"
        keys: dict[str, SpendMetrics] = defaultdict(SpendMetrics)
        for key, key_metrics in key_totals[team_id].items():
            keys[key_label(alias, key_meta[team_id][key])] += key_metrics
        rest = metrics - sum(keys.values(), SpendMetrics())
        if rest:  # keys past the ones the gateway itemises
            keys["other keys"] += rest
        rows.append(Row(label, metrics, note, tuple(Row(name, m) for name, m in most_spent(keys))))
    return sorted(rows, key=spent, reverse=True)


def by_end_user(days: Sequence[DailyActivity], scope: Scope) -> list[Row]:
    """A row per end user (the request's `user`), noting the teams of the keys it came through."""
    totals: dict[str, SpendMetrics] = defaultdict(SpendMetrics)
    teams: dict[str, set[str]] = defaultdict(set)
    for day in days:
        for end_user, activity in day.breakdown.entities.items():
            metrics, kept = scope.counted(activity)
            totals[end_user] += metrics
            for used in kept.values():
                team_id = used.metadata.team_id
                if team_id is None:
                    teams[end_user].add("no team")
                elif team_id in scope.live_teams:
                    teams[end_user].add(scope.live_teams[team_id] or team_id[:8])
                else:
                    teams[end_user].add("a deleted team")
    return [Row(name, m, ", ".join(sorted(teams[name]))) for name, m in most_spent(totals) if m]


def by_model(days: Sequence[DailyActivity], scope: Scope) -> list[Row]:
    totals: dict[str, SpendMetrics] = defaultdict(SpendMetrics)
    for day in days:
        for group, activity in day.breakdown.model_groups.items():
            totals[group] += scope.counted(activity)[0]
    return [Row(name, m) for name, m in most_spent(totals) if m]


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


def total(rows: Iterable[Row]) -> SpendMetrics:
    return sum((row.metrics for row in rows), SpendMetrics())


def spent(row: Row) -> tuple[float, int]:
    return row.metrics.spend, row.metrics.api_requests


def most_spent(totals: dict[str, SpendMetrics]) -> list[tuple[str, SpendMetrics]]:
    return sorted(totals.items(), key=lambda item: (item[1].spend, item[1].api_requests), reverse=True)


def dollars(spend: float) -> str:
    if abs(spend) < 5e-5:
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


def show(rows: Sequence[Row], by: By, start: date, end: date) -> None:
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
        caption="in / out: prompt and completion tokens; spend in the model groups' made-up prices",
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


def run(
    admin: GatewayAdmin,
    *,
    configured: set[str],
    by: By,
    team: str | None,
    start: date,
    end: date,
    include_probe: bool,
    include_deleted: bool,
    as_json_output: bool,
) -> None:
    teams = admin.teams()
    team_ids: list[str] = []
    if team is not None:
        found = next((t for t in teams if t.team_alias == team), None)
        if found is None:
            existing = ", ".join(sorted(alias for t in teams if (alias := t.team_alias)))
            raise LabError(f"no team {team!r} on the gateway (a deleted one can't be picked); it has {existing}")
        team_ids = [found.team_id]

    def scope() -> Scope:
        return Scope({t.team_id: t.team_alias for t in teams}, include_probe, include_deleted)

    counting = scope()
    if by is By.end_user:
        rows = by_end_user(admin.daily_activity("customer", start, end, team_ids), counting)
    elif by is By.model:
        rows = by_model(admin.daily_activity("team", start, end, team_ids), counting)
    else:
        rows = by_team(admin.daily_activity("team", start, end, team_ids), counting, configured)
    if as_json_output:
        not_shown = {reason: as_json([Row(reason, m)])[0] for reason, m in counting.hidden.items() if m}
        document = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "by": by.value,
            "rows": as_json(rows),
            "not_shown": not_shown,
        }
        print(json.dumps(document, indent=2))
        return
    if rows:
        show(rows, by, start, end)
    else:
        report.note(f"No requests to show between {start} and {end} (UTC).")
    note = hidden_note(counting.hidden)
    if note:
        report.note(note)
    if rows and by is By.end_user:
        # The end-user table only holds requests that named a `user`; the team table holds them all.
        everything = total(by_model(admin.daily_activity("team", start, end, team_ids), scope()))
        without_user = everything.api_requests - total(rows).api_requests
        if without_user > 0:
            report.note(f"{without_user} of {everything.api_requests} requests named no end user, so they aren't here.")
        report.note("Teams are those of the keys each end user used, as they are now; --team filters the same way.")


def today_utc() -> date:
    return datetime.now(UTC).date()
