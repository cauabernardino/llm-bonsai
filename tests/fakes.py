"""Fakes shared by several test modules."""

import json
from collections.abc import Mapping
from typing import Any

import httpx

from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.gateway import GatewayAdmin


class FakeSecrets:
    """The cluster's Secrets, as `Credentials` reads and writes them: decoded, like `Kube` returns them."""

    def __init__(self, **secrets: dict[str, str]) -> None:
        self.secrets = secrets  # name → data
        self.writes = 0

    def secret_data(self, namespace: str, name: str) -> dict[str, str] | None:
        found = self.secrets.get(name)
        return dict(found) if found is not None else None

    def patch_secret(self, namespace: str, name: str, changes: Mapping[str, str | None]) -> None:
        data = self.secrets.setdefault(name, {})
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        self.writes += 1


def credentials(**values: str) -> Credentials:
    """Credentials holding `values`, in a cluster of their own."""
    return Credentials(FakeSecrets(**({"llm-bonsai-credentials": values} if values else {})))


class FakeLiteLLM:
    """Just enough of LiteLLM's /team, /key and /user endpoints, recording every call."""

    def __init__(self, teams: dict[str, str], valid_keys: tuple[str, ...] = ()) -> None:
        self.teams = dict(teams)  # alias -> id
        self.unnamed: list[str] = []  # ids of teams made without an alias
        self.valid_keys = set(valid_keys)
        self.aliases: dict[str, str] = {}  # key -> its alias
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
                {"spend": 0.0123, "blocked": key in self.blocked_keys, "key_alias": self.aliases.get(key)}
                for key in body["keys"]
                if key in self.valid_keys
            ]
            return httpx.Response(200, json={"key": body["keys"], "info": rows})
        if path == "/user/info":
            return httpx.Response(200 if body["user_id"] in self.users else 404, json={})
        if path == "/user/new":
            self.users[body["user_id"]] = body["user_role"]
            return httpx.Response(200, json={})
        if path == "/key/generate":
            key = f"sk-{body['key_alias']}"
            self.aliases[key] = body["key_alias"]
            return httpx.Response(200, json={"key": key})
        return httpx.Response(200, json={})

    def team(self, alias: str | None, team_id: str) -> dict[str, Any]:
        members = [{"user_id": "default_user_id", "role": "admin"}]
        members += [{"user_id": user_id, "role": "user"} for user_id in sorted(self.members.get(team_id, ()))]
        return {"team_alias": alias, "team_id": team_id, "members_with_roles": members}

    def admin(self) -> GatewayAdmin:
        return GatewayAdmin(httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(self.handle)))

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]
