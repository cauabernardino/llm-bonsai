"""What `usage` makes of the gateway's daily activity."""

from datetime import date
from typing import Any

import httpx
import pytest

from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.commands.usage import dollars, hidden_note, window
from llm_bonsai.core.errors import LabError
from llm_bonsai.core.usage import (
    Scope,
    alias_from_keys,
    as_json,
    by_end_user,
    by_model,
    by_team,
    key_label,
)
from llm_bonsai.models.usage import DailyActivity, KeyMetadata, SpendMetrics

TODAY = date(2026, 11, 29)
LIVE = {"id-support": "support-bot", "id-search": "search", "id-ui": "made-in-the-ui"}  # id-gone was deleted


def everything() -> Scope:
    return Scope(dict(LIVE), include_probe=True, include_deleted=True)


def metrics(requests: int, spend: float = 0.0, failed: int = 0) -> dict[str, Any]:
    return {"api_requests": requests, "failed_requests": failed, "prompt_tokens": 10 * requests, "spend": spend}


def key(requests: int, spend: float = 0.0, failed: int = 0, **metadata: Any) -> dict[str, Any]:
    return {"metrics": metrics(requests, spend, failed), "metadata": {"key_exists": True, **metadata}}


def day(when: str, entities: dict[str, Any], model_groups: dict[str, Any] | None = None) -> DailyActivity:
    return DailyActivity.model_validate(
        {"date": when, "breakdown": {"entities": entities, "model_groups": model_groups or {}}}
    )


TEAM_DAYS = [
    day(
        "2026-11-28",
        {
            "id-support": {
                "metrics": metrics(3, 0.3),
                "metadata": {"team_alias": "support-bot"},
                "api_key_breakdown": {"h1": key(3, 0.3, key_alias="support-bot-key", team_id="id-support")},
            },
            "id-gone": {  # a deleted team: no alias any more
                "metrics": metrics(2, 0.02),
                "metadata": {},
                "api_key_breakdown": {
                    "h2": key(1, 0.01, key_alias="search-key", team_id="id-gone", key_exists=False),
                    "h3": key(
                        1, 0.01, key_alias="search/bob-key", user_id="search/bob", team_id="id-gone", key_exists=False
                    ),
                },
            },
        },
        {"chat-small": {"metrics": metrics(5, 0.32)}},
    ),
    day(
        "2026-11-29",
        {
            "id-support": {
                "metrics": metrics(1, 0.1),
                "metadata": {"team_alias": "support-bot"},
                "api_key_breakdown": {"h1": key(1, 0.1, key_alias="support-bot-key", team_id="id-support")},
            },
            "id-search": {
                "metrics": metrics(4, 0.04, failed=1),
                "metadata": {"team_alias": "search"},
                "api_key_breakdown": {
                    "h4": key(
                        2, 0.02, failed=1, key_alias="search/alice-key", user_id="search/alice", team_id="id-search"
                    ),
                    "h5": key(2, 0.02, key_alias="hand-made", team_id="id-search"),
                },
            },
            "id-ui": {"metrics": metrics(1), "metadata": {"team_alias": "made-in-the-ui"}, "api_key_breakdown": {}},
            "Unassigned": {
                "metrics": metrics(1),
                "metadata": {},
                "api_key_breakdown": {"litellm_proxy_master_key": key(1, user_id="default_user_id")},
            },
        },
        {"chat-small": {"metrics": metrics(4, 0.14)}, "embed": {"metrics": metrics(3)}},
    ),
]


def test_the_window_is_the_last_seven_utc_days_by_default() -> None:
    assert window(None, None, None, TODAY) == (date(2026, 11, 23), TODAY)
    assert window(1, None, None, TODAY) == (TODAY, TODAY)
    assert window(None, date(2026, 11, 1), None, TODAY) == (date(2026, 11, 1), TODAY)
    assert window(None, date(2026, 11, 1), date(2026, 11, 2), TODAY) == (date(2026, 11, 1), date(2026, 11, 2))


@pytest.mark.parametrize(
    ("days", "since", "until", "complaint"),
    [
        (3, date(2026, 11, 1), None, "not both"),
        (None, None, date(2026, 11, 1), "--until needs --since"),
        (None, date(2026, 11, 5), date(2026, 11, 1), "is after"),
        (0, None, None, "at least 1"),
    ],
)
def test_impossible_windows_are_refused(
    days: int | None, since: date | None, until: date | None, complaint: str
) -> None:
    with pytest.raises(LabError, match=complaint):
        window(days, since, until, TODAY)


@pytest.mark.parametrize(
    ("team", "metadata", "label"),
    [
        ("search", {"user_id": "search/alice", "key_alias": "search/alice-key"}, "search/alice"),
        ("search", {"user_id": "search/bob", "key_exists": False}, "search/bob (deleted)"),
        ("search", {"key_alias": "search-key"}, "team key"),
        ("payments-ai", {"key_alias": "probe-limits-1a2b3c", "key_exists": False}, "deleted keys"),
        ("search", {"key_alias": "hand-made"}, "hand-made (unknown key)"),
        (None, {"user_id": "default_user_id"}, "master key"),
    ],
)
def test_keys_are_named_after_who_holds_them(team: str | None, metadata: dict[str, Any], label: str) -> None:
    assert key_label(team, KeyMetadata.model_validate(metadata)) == label


def test_a_deleted_teams_alias_comes_back_from_its_keys() -> None:
    assert alias_from_keys([KeyMetadata(key_alias="x"), KeyMetadata(user_id="search/bob")]) == "search"
    assert alias_from_keys([KeyMetadata(key_alias="marketing-key")]) == "marketing"
    assert alias_from_keys([KeyMetadata(key_alias="probe-limits-1a2b3c")]) is None


def test_teams_add_up_over_days_with_their_keys_under_them() -> None:
    found = by_team(TEAM_DAYS, everything(), configured={"search"})
    rows = {(row.label, row.note): row for row in found}
    support = rows[("support-bot", "probe team")]
    assert support.metrics.api_requests == 4 and support.metrics.spend == pytest.approx(0.4)
    assert [(k.label, k.metrics.api_requests) for k in support.keys] == [("team key", 4)]
    gone = rows[("search", "deleted team")]  # named after its keys, next to today's search
    assert {k.label for k in gone.keys} == {"team key (deleted)", "search/bob (deleted)"}
    assert rows[("search", "")].metrics.failed_requests == 1
    assert {k.label for k in rows[("search", "")].keys} == {"search/alice", "hand-made (unknown key)"}
    assert ("made-in-the-ui", "not in the lab config") in rows
    assert [k.label for k in rows[("no team", "")].keys] == ["master key"]
    assert found[0].label == "support-bot"  # most spend first


def test_end_users_name_the_teams_their_keys_belong_to() -> None:
    days = [
        day(
            "2026-11-29",
            {
                "alice": {
                    "metrics": metrics(2, 0.2),
                    "api_key_breakdown": {"h": key(2, 0.2, team_id="id-search"), "g": key(0, team_id="id-gone")},
                },
                "chat-1234": {"metrics": metrics(1), "api_key_breakdown": {"m": key(1, team_id=None)}},
            },
        )
    ]
    rows = by_end_user(days, Scope({"id-search": "search"}, include_probe=True, include_deleted=True))
    assert [(row.label, row.note) for row in rows] == [("alice", "a deleted team, search"), ("chat-1234", "no team")]


def test_model_groups_add_up_over_days() -> None:
    assert [(row.label, row.metrics.api_requests) for row in by_model(TEAM_DAYS, everything())] == [
        ("chat-small", 9),
        ("embed", 3),
    ]


def test_spend_is_shown_to_the_cent_or_to_the_hundredth_of_a_cent() -> None:
    assert [dollars(spend) for spend in (0, 1.4228, 0.0127)] == ["$0", "$1.42", "$0.0127"]


def test_json_rows_round_away_float_noise() -> None:
    rows = by_model(
        [
            day("2026-11-29", {}, {"chat": {"metrics": {"spend": 0.1}}}),
            day("2026-11-28", {}, {"chat": {"metrics": {"spend": 0.2}}}),
        ],
        everything(),
    )
    assert as_json(rows)[0]["spend"] == 0.3


def test_daily_activity_asks_for_the_whole_range_at_once() -> None:
    seen: list[httpx.URL] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"results": [{"date": "2026-11-29", "breakdown": {}}], "metadata": {}})

    admin = GatewayAdmin(httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(handle)))
    found = admin.daily_activity("customer", date(2026, 11, 23), TODAY, team_ids=["id-search"])
    assert [d.date for d in found] == ["2026-11-29"]
    assert seen[0].path == "/customer/daily/activity/aggregated"
    assert dict(seen[0].params) == {
        "start_date": "2026-11-23",
        "end_date": "2026-11-29",
        "api_key_limit": "1000",
        "team_ids": "id-search",
    }


def test_a_live_team_without_an_alias_isnt_called_deleted() -> None:
    days = [day("2026-11-29", {"id-anonymous-team": {"metrics": metrics(1), "metadata": {"team_alias": None}}})]
    [row] = by_team(days, Scope({"id-anonymous-team": None}), configured=set())
    assert (row.label, row.note) == ("id-anony", "no alias")


def test_keys_the_gateway_didnt_itemise_still_add_up_to_the_team() -> None:
    days = [
        day(
            "2026-11-29",
            {
                "id-search": {
                    "metrics": metrics(5, 0.5),
                    "metadata": {"team_alias": "search"},
                    "api_key_breakdown": {"h": key(3, 0.3, key_alias="search-key")},
                }
            },
        )
    ]
    [row] = by_team(days, Scope({"id-search": "search"}), configured={"search"})
    assert [(k.label, k.metrics.api_requests) for k in row.keys] == [("team key", 3), ("other keys", 2)]


def test_ranges_past_the_gateways_cap_are_refused_before_asking() -> None:
    assert window(401, None, None, TODAY)[0] == date(2025, 10, 25)
    with pytest.raises(LabError, match="at most 401 days"):
        window(402, None, None, TODAY)
    with pytest.raises(LabError, match="is after today"):
        window(None, date(2026, 12, 1), None, TODAY)


def test_spend_metrics_add_and_subtract_without_float_crumbs() -> None:
    three = SpendMetrics(spend=0.1) + SpendMetrics(spend=0.2)
    assert not three - SpendMetrics(spend=0.3) and SpendMetrics(api_requests=1)


def test_by_default_probe_traffic_and_deleted_teams_and_keys_are_left_out_and_tallied() -> None:
    scope = Scope(dict(LIVE))
    rows = by_team(TEAM_DAYS, scope, configured={"search"})
    assert [(row.label, row.note) for row in rows] == [("search", ""), ("made-in-the-ui", "not in the lab config")]
    assert scope.hidden["probe"].api_requests == 5  # support-bot's team key, and the master key
    assert scope.hidden["deleted"].api_requests == 2  # the deleted team's keys
    assert hidden_note(scope.hidden) == (
        "Not shown: 5 requests ($0.4000) from the probe teams and the master key (--include-probe); "
        "2 requests ($0.0200) from deleted teams and keys (--include-deleted)."
    )


def test_a_deleted_key_of_a_live_team_comes_off_the_teams_row() -> None:
    days = [
        day(
            "2026-11-29",
            {
                "id-search": {
                    "metrics": metrics(3, 0.3),
                    "metadata": {"team_alias": "search"},
                    "api_key_breakdown": {
                        "h1": key(2, 0.2, key_alias="search/alice-key", user_id="search/alice"),
                        "h2": key(1, 0.1, key_alias="search/bob-key", user_id="search/bob", key_exists=False),
                    },
                }
            },
        )
    ]
    [row] = by_team(days, Scope({"id-search": "search"}), configured={"search"})
    assert row.metrics.api_requests == 2 and [k.label for k in row.keys] == ["search/alice"]
    with_deleted = Scope({"id-search": "search"}, include_deleted=True)
    [row] = by_team(days, with_deleted, configured={"search"})
    assert row.metrics.api_requests == 3 and not with_deleted.hidden


def test_the_master_key_is_probe_traffic_never_deleted() -> None:
    master = KeyMetadata(user_id="default_user_id", key_exists=False)
    assert Scope({}).why_hidden(master) == "probe"
    assert Scope({}, include_probe=True).why_hidden(master) is None


def test_end_users_with_only_probe_traffic_drop_out() -> None:
    days = [
        day(
            "2026-11-29",
            {
                "smoke-1234": {
                    "metrics": metrics(4),
                    "api_key_breakdown": {
                        "h": key(3, team_id="id-support"),
                        "litellm_proxy_master_key": key(1, user_id="default_user_id", key_exists=False),
                    },
                },
                "search/joe": {"metrics": metrics(2), "api_key_breakdown": {"j": key(2, team_id="id-search")}},
            },
        )
    ]
    assert [row.label for row in by_end_user(days, Scope(dict(LIVE)))] == ["search/joe"]
