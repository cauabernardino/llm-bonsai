"""The gateway's management API and the teams setup, against a fake LiteLLM."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values
from pydantic import ValidationError

from llm_bonsai.catalog import SCRAPE_KEY_ENV, probe_teams
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.commands.setup.prometheus import SCRAPE_LIMITS, ensure_scrape_key
from llm_bonsai.commands.setup.teams import ensure_teams, planned
from llm_bonsai.config.env import EnvFile
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Pod
from llm_bonsai.models.langfuse import Observation

TEAMS = probe_teams(LabConfig().default_chat, LabConfig().default_embed)


class FakeLiteLLM:
    """Just enough of LiteLLM's /team, /key and /user endpoints, recording every call."""

    def __init__(self, teams: dict[str, str], valid_keys: tuple[str, ...] = ()) -> None:
        self.teams = dict(teams)  # alias -> id
        self.unnamed: list[str] = []  # ids of teams made without an alias
        self.valid_keys = set(valid_keys)
        self.blocked_keys: set[str] = set()
        self.users: dict[str, str] = {}  # id -> role
        self.members: dict[str, set[str]] = {}  # team id -> user ids
        self.calls: list[tuple[str, Any]] = []
        self.urls: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.urls.append(str(request.url))
        body: dict[str, Any] = json.loads(request.content) if request.content else dict(request.url.params)
        self.calls.append((path, body))
        if path == "/team/list":
            listed = [self.team(alias, team_id) for alias, team_id in self.teams.items()]
            return httpx.Response(200, json=listed + [self.team(None, team_id) for team_id in self.unnamed])
        if path == "/team/new":
            self.teams[body["team_alias"]] = f"id-{body['team_alias']}"
            return httpx.Response(200, json=self.team(body["team_alias"], self.teams[body["team_alias"]]))
        if path == "/team/delete":
            self.teams = {a: i for a, i in self.teams.items() if i not in body["team_ids"]}
            self.unnamed = [i for i in self.unnamed if i not in body["team_ids"]]
        if path == "/team/member_add":
            self.users.setdefault(body["member"]["user_id"], "internal_user")
            self.members.setdefault(body["team_id"], set()).add(body["member"]["user_id"])
        if path == "/team/member_delete":
            self.members[body["team_id"]].discard(body["user_id"])
        if path == "/user/delete":
            for user_id in body["user_ids"]:
                del self.users[user_id]
        if path == "/v2/key/info":
            rows = [
                {"spend": 0.0123, "blocked": key in self.blocked_keys} for key in body["keys"] if key in self.valid_keys
            ]
            return httpx.Response(200, json={"key": body["keys"], "info": rows})
        if path == "/user/info":
            return httpx.Response(200 if body["user_id"] in self.users else 404, json={})
        if path == "/user/new":
            self.users[body["user_id"]] = body["user_role"]
            return httpx.Response(200, json={})
        if path == "/key/generate":
            return httpx.Response(200, json={"key": f"sk-{body['key_alias']}"})
        return httpx.Response(200, json={})

    def team(self, alias: str | None, team_id: str) -> dict[str, Any]:
        members = [{"user_id": "default_user_id", "role": "admin"}]
        members += [{"user_id": user_id, "role": "user"} for user_id in sorted(self.members.get(team_id, ()))]
        return {"team_alias": alias, "team_id": team_id, "members_with_roles": members}

    def admin(self) -> GatewayAdmin:
        return GatewayAdmin(httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(self.handle)))

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]


def test_team_id_of_a_missing_team_points_at_setup_teams() -> None:
    with pytest.raises(LabError, match="setup teams"):
        FakeLiteLLM({}).admin().team_id("payments-ai")


def test_key_spend_reads_key_info() -> None:
    assert FakeLiteLLM({}, valid_keys=("sk-1",)).admin().key_spend("sk-1") == 0.0123


def test_key_spend_of_an_unknown_key_fails_clearly() -> None:
    with pytest.raises(LabError, match="no live key"):
        FakeLiteLLM({}).admin().key_spend("sk-gone")


def test_a_blocked_key_is_not_valid() -> None:
    fake = FakeLiteLLM({}, valid_keys=("sk-1",))
    fake.blocked_keys.add("sk-1")
    assert not fake.admin().key_is_valid("sk-1")


def test_keys_never_go_in_the_url() -> None:
    fake = FakeLiteLLM({}, valid_keys=("sk-1",))
    admin = fake.admin()
    admin.key_is_valid("sk-1")
    admin.key_spend("sk-1")
    assert fake.urls and all("sk-1" not in url for url in fake.urls)


def test_ensure_teams_creates_teams_and_saves_new_keys(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({}), EnvFile(tmp_path / ".env")

    ensure_teams(fake.admin(), env, TEAMS)

    assert set(fake.teams) == {team.alias for team in TEAMS}
    for team in TEAMS:
        assert env.get(team.env_var) == f"sk-{team.alias}-key"
    assert fake.paths().count("/key/delete") == len(TEAMS)  # stale aliases cleared first


def test_ensure_teams_keeps_a_valid_key_and_updates_its_limits(tmp_path: Path) -> None:
    team = TEAMS[0]
    env = EnvFile(tmp_path / ".env")
    env.set(team.env_var, "sk-existing")
    fake = FakeLiteLLM({t.alias: f"id-{t.alias}" for t in TEAMS}, valid_keys=("sk-existing",))

    ensure_teams(fake.admin(), env, TEAMS)

    assert env.get(team.env_var) == "sk-existing"
    assert ("/key/update", {"key": "sk-existing", **team.key_limits()}) in fake.calls
    assert "/team/new" not in fake.paths()
    # The team's own model list too: the gateway refuses a model the team lacks, whatever the key allows.
    team_update = {"team_id": f"id-{team.alias}", "models": list(team.models), "rpm_limit": None, "max_budget": None}
    assert ("/team/update", team_update) in fake.calls  # a probe team's limits are on its key


def test_scrape_key_belongs_to_a_read_only_admin_and_only_reaches_metrics(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({}), EnvFile(tmp_path / ".env")

    key = ensure_scrape_key(fake.admin(), env)

    assert fake.users == {"prometheus": "proxy_admin_viewer"}
    generated = next(body for path, body in fake.calls if path == "/key/generate")
    assert generated == {"user_id": "prometheus", "key_alias": "prometheus-scrape", **SCRAPE_LIMITS}
    assert env.get(SCRAPE_KEY_ENV) == key == "sk-prometheus-scrape"


def test_scrape_key_is_kept_while_valid(tmp_path: Path) -> None:
    env = EnvFile(tmp_path / ".env")
    env.set(SCRAPE_KEY_ENV, "sk-existing")
    fake = FakeLiteLLM({}, valid_keys=("sk-existing",))

    assert ensure_scrape_key(fake.admin(), env) == "sk-existing"
    assert ("/key/update", {"key": "sk-existing", **SCRAPE_LIMITS}) in fake.calls
    assert "/key/generate" not in fake.paths()


def test_ensure_user_leaves_an_existing_user_alone() -> None:
    fake = FakeLiteLLM({})
    fake.users["prometheus"] = "proxy_admin_viewer"

    fake.admin().ensure_user("prometheus", role="proxy_admin_viewer")

    assert "/user/new" not in fake.paths()


def test_gateway_pod_from_the_kubernetes_api() -> None:
    pod = Pod.model_validate(
        {
            "metadata": {"name": "litellm-abc", "deletionTimestamp": "2026-11-28T10:00:00Z", "uid": "ignored"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}], "phase": "Running"},
        }
    )
    assert (pod.name, pod.ready, pod.terminating) == ("litellm-abc", True, True)
    new = Pod.model_validate({"metadata": {"name": "new"}, "status": {"conditions": None}})
    assert (new.name, new.ready, new.terminating) == ("new", False, False)


def test_api_records_refuse_what_they_cant_use() -> None:
    with pytest.raises(ValidationError):
        Pod.model_validate({"metadata": {}})  # no name
    with pytest.raises(ValidationError):
        Observation.model_validate({"id": "x", "traceId": "t", "type": "SPAN", "level": "DEFAULT", "startTime": "soon"})


def test_observation_from_the_langfuse_api() -> None:
    generation = Observation.model_validate(
        {
            "id": "2b9c19f7ea8ae5d0",
            "traceId": "7f77cd706fc8037ddc7022d3575c95da",
            "parentObservationId": None,
            "type": "GENERATION",
            "name": "litellm_request",
            "promptName": "",
            "promptVersion": None,
            "startTime": "2026-11-27T23:04:01.062Z",
            "level": "DEFAULT",
            "latency": 0.825,
            "model": "chat-small",
            "statusMessage": "",
            "totalUsage": 413,
            "totalCost": 0.0426,
            "metadata": {"attributes.langfuse.trace.tags": ["user_api_key_team_alias:payments-ai"]},
        }
    )
    assert (generation.total_tokens, generation.total_cost, generation.latency) == (413, 0.0426, 0.825)
    assert generation.tags == ["user_api_key_team_alias:payments-ai"]
    assert generation.start_time.tzinfo is not None
    assert generation.parent_id is None and generation.prompt_name is None


SEARCH = LabConfig.model_validate(
    {
        "teams": [
            {
                "alias": "search",
                "models": ["chat-small", "embed"],
                "rpm_limit": 60,
                "members": [{"name": "alice", "models": ["chat-small"], "rpm_limit": 10}, {"name": "bob"}],
            }
        ]
    }
)


def test_configured_teams_come_after_the_probe_teams_with_their_limits_on_the_team() -> None:
    teams = planned(SEARCH)
    assert [team.alias for team in teams] == ["payments-ai", "support-bot", "search"]
    search = teams[2]
    assert search.team_limits() == {"rpm_limit": 60, "max_budget": None}
    assert search.key_limits() == {"models": ["chat-small", "embed"], "rpm_limit": None, "max_budget": None}
    alice, bob = search.members
    assert (alice.user_id, alice.env_var, alice.models) == ("search/alice", "LITELLM_KEY_SEARCH_ALICE", ("chat-small",))
    assert bob.models == ("chat-small", "embed")  # the team's, when the config leaves them out


def test_members_join_their_team_once_and_get_keys_of_their_own(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({}), EnvFile(tmp_path / ".env")

    ensure_teams(fake.admin(), env, planned(SEARCH))

    assert fake.members["id-search"] == {"search/alice", "search/bob"}
    alice_key = next(
        body for path, body in fake.calls if path == "/key/generate" and body.get("user_id") == "search/alice"
    )
    assert alice_key == {
        "team_id": "id-search",
        "user_id": "search/alice",
        "key_alias": "search/alice-key",
        "models": ["chat-small"],
        "rpm_limit": 10,
        "max_budget": None,
    }
    assert env.get("LITELLM_KEY_SEARCH_ALICE") == "sk-search/alice-key"

    fake.valid_keys |= {key for key in dotenv_values(env.path).values() if key}
    fake.calls.clear()
    ensure_teams(fake.admin(), env, planned(SEARCH))
    assert "/team/member_add" not in fake.paths() and "/key/generate" not in fake.paths()


def test_what_the_config_dropped_is_only_reported_without_prune(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({}), EnvFile(tmp_path / ".env")
    ensure_teams(fake.admin(), env, planned(SEARCH))
    fake.calls.clear()

    ensure_teams(fake.admin(), env, planned(LabConfig()))

    assert not {"/team/delete", "/team/member_delete", "/user/delete"} & set(fake.paths())
    assert "search" in fake.teams and env.find("LITELLM_KEY_SEARCH_ALICE")


def test_prune_deletes_dropped_teams_and_members_with_their_users_and_env_entries(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({"made-in-the-ui": "id-ui"}), EnvFile(tmp_path / ".env")
    ensure_teams(fake.admin(), env, planned(SEARCH))
    without_bob = LabConfig.model_validate(
        {"teams": [{"alias": "search", "models": ["chat-small"], "members": [{"name": "alice"}]}]}
    )

    ensure_teams(fake.admin(), env, planned(without_bob), prune=True)

    assert set(fake.teams) == {"payments-ai", "support-bot", "search"}  # the probe teams are always planned
    assert fake.members["id-search"] == {"search/alice"} and "search/bob" not in fake.users
    assert env.find("LITELLM_KEY_SEARCH_BOB") is None and env.find("LITELLM_KEY_SEARCH_ALICE")

    ensure_teams(fake.admin(), env, planned(LabConfig()), prune=True)

    assert "search" not in fake.teams and not fake.users
    assert env.find("LITELLM_KEY_SEARCH") is None and env.find("LITELLM_KEY_SEARCH_ALICE") is None
    assert env.find("LITELLM_KEY_SUPPORT_BOT")


def test_prune_asks_first_and_stops_when_refused(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({"made-in-the-ui": "id-ui"}), EnvFile(tmp_path / ".env")
    asked: list[str] = []

    def refuse(what: str) -> None:
        asked.append(what)
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        ensure_teams(fake.admin(), env, planned(LabConfig()), prune=True, confirm=refuse)
    assert asked == ["team made-in-the-ui"] and "made-in-the-ui" in fake.teams


def test_prune_leaves_alone_what_setup_teams_didnt_make(tmp_path: Path) -> None:
    env = EnvFile(tmp_path / ".env")
    env.set(SCRAPE_KEY_ENV, "sk-scrape")
    # UI-made teams whose names map onto keys the lab uses, and one with no alias at all.
    fake = FakeLiteLLM({"prometheus": "id-prom", "support_bot": "id-sb"})
    fake.unnamed.append("id-anonymous")
    fake.members["id-prom"] = {"carol"}
    fake.users["carol"] = "internal_user"
    ensure_teams(fake.admin(), env, planned(SEARCH))
    fake.members["id-search"].add("search/ALICE")  # added in the UI
    fake.users["search/ALICE"] = "internal_user"

    ensure_teams(fake.admin(), env, planned(SEARCH), prune=True)

    assert set(fake.teams) == {"payments-ai", "support-bot", "search"} and not fake.unnamed
    assert env.find(SCRAPE_KEY_ENV) == "sk-scrape" and env.find("LITELLM_KEY_SUPPORT_BOT")
    assert env.find("LITELLM_KEY_SEARCH_ALICE")
    assert fake.members["id-search"] == {"search/alice", "search/bob"}
    assert {"carol", "search/ALICE"} <= set(fake.users)  # users it didn't create are kept


def test_a_member_made_team_admin_in_the_ui_is_still_a_member(tmp_path: Path) -> None:
    fake, env = FakeLiteLLM({}), EnvFile(tmp_path / ".env")
    ensure_teams(fake.admin(), env, planned(SEARCH))
    original = fake.team

    def alice_is_admin(alias: str | None, team_id: str) -> dict[str, Any]:
        team = original(alias, team_id)
        for member in team["members_with_roles"]:
            if member["user_id"] == "search/alice":
                member["role"] = "admin"
        return team

    fake.team = alice_is_admin  # type: ignore[method-assign]
    fake.calls.clear()
    ensure_teams(fake.admin(), env, planned(SEARCH))
    assert "/team/member_add" not in fake.paths()
