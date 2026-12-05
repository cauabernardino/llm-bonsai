"""The LiteLLM gateway: the OpenAI SDK for traffic, httpx for its management API.

It is reached through a port-forward opened on first use (see `tunnels`).
"""

import time
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import date
from typing import Any, Literal

import httpx
import openai

from llm_bonsai import report
from llm_bonsai.catalog import GATEWAY, GATEWAY_POD_LABELS, MASTER_KEY_ENV
from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.tunnels import Tunnels
from llm_bonsai.errors import LabError
from llm_bonsai.models.gateway import GatewayTeam, HealthReport, KeyInfo
from llm_bonsai.models.kube import Pod
from llm_bonsai.models.usage import DailyActivity

# The most keys LiteLLM's daily activity itemises (its default is 100).
KEY_LIMIT = 1000
# A port-forward pinned to a pod that is shutting down accepts connections but never
# answers; after this long without an answer, reconnect to pick a live pod.
RECONNECT_AFTER_S = 5
# LiteLLM gives each health check 60 s (HEALTH_CHECK_TIMEOUT_SECONDS); a model Ollama must load first is slow.
HEALTH_TIMEOUT_S = 90


class GatewayAdmin:
    """LiteLLM's management API (teams and virtual keys), authenticated with the master key."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def model_health(self, group: str) -> list[str]:
        """Why the group's deployments failed when the gateway sent each a request just now (LiteLLM's /health);
        empty when one answered. Each check is a real request, traced in Langfuse like any other."""
        response = self._http.get("/health", params={"model": group}, timeout=HEALTH_TIMEOUT_S)
        if response.status_code != 503:  # none answered: the same body, with 503
            response.raise_for_status()
        found = HealthReport.model_validate(response.json())
        if found.healthy_count:
            return []
        errors = [
            " ".join((endpoint.error or "no reason given").split())[:200] for endpoint in found.unhealthy_endpoints
        ]
        return errors or ["the gateway has no deployment for it"]

    def teams(self) -> list[GatewayTeam]:
        found: list[Any] = self._http.get("/team/list").raise_for_status().json()
        return [GatewayTeam.model_validate(team) for team in found]

    def find_team(self, alias: str) -> GatewayTeam | None:
        return next((team for team in self.teams() if team.team_alias == alias), None)

    def team_id(self, alias: str) -> str:
        found = self.find_team(alias)
        if found is None:
            raise LabError(f"team {alias!r} not found; run `llm-bonsai apply`")
        return found.team_id

    def ensure_team(self, alias: str, models: list[str], **limits: Any) -> GatewayTeam:
        """The team, created if it doesn't exist yet, allowing exactly `models` within `limits`.

        The gateway checks a request's model against the team's list as well as the key's, so an
        existing team's list is brought up to date too.
        """
        found = self.find_team(alias)
        if found is not None:
            body = {"team_id": found.team_id, "models": models, **limits}
            self._http.post("/team/update", json=body).raise_for_status()
            return found
        created = self._http.post("/team/new", json={"team_alias": alias, "models": models, **limits})
        return GatewayTeam.model_validate(created.raise_for_status().json())

    def delete_team(self, team_id: str) -> None:
        """The team and every key in it."""
        self._http.post("/team/delete", json={"team_ids": [team_id]}).raise_for_status()

    def add_member(self, team_id: str, user_id: str) -> None:
        """Creates the user too, if the gateway doesn't have it yet. Refused for a user already in the team."""
        body = {"team_id": team_id, "member": {"role": "user", "user_id": user_id}}
        self._http.post("/team/member_add", json=body).raise_for_status()

    def remove_member(self, team_id: str, user_id: str) -> None:
        """The member's keys in the team go with it; the user stays."""
        self._http.post("/team/member_delete", json={"team_id": team_id, "user_id": user_id}).raise_for_status()

    def delete_user(self, user_id: str) -> None:
        self._http.post("/user/delete", json={"user_ids": [user_id]}).raise_for_status()

    def _key_info(self, key: str) -> KeyInfo | None:
        """The key's record, or None if the gateway has no live key by that value.

        v2 takes the key in the body, which keeps it out of access logs; v1's GET /key/info
        also answers for deleted keys, from their archive.
        """
        rows: list[Any] = self._http.post("/v2/key/info", json={"keys": [key]}).raise_for_status().json()["info"]
        return KeyInfo.model_validate(rows[0]) if rows else None

    def key_is_valid(self, key: str, alias: str) -> bool:
        """Whether the key is live, unblocked, and the one named `alias`: a credential whose name another holder's
        key could share (search/alice-env's own and search/alice's for env) must not be taken for it."""
        info = self._key_info(key)
        return info is not None and not info.blocked and info.key_alias == alias

    def key_spend(self, key: str) -> float:
        """The spend Postgres has recorded for a key so far."""
        info = self._key_info(key)
        if info is None:
            raise LabError("the gateway has no live key by that value")
        return info.spend

    def generate_key(self, team_id: str, alias: str, user_id: str | None = None, **limits: Any) -> str:
        """A key in the team; with `user_id`, a member's key, which must be in the team already."""
        owner = {"team_id": team_id} if user_id is None else {"team_id": team_id, "user_id": user_id}
        response = self._http.post("/key/generate", json={**owner, "key_alias": alias, **limits})
        return str(response.raise_for_status().json()["key"])

    def ensure_user(self, user_id: str, role: str) -> None:
        """Create the user without a key of its own; one that already exists is left alone."""
        if self._http.get("/user/info", params={"user_id": user_id}).status_code == 200:
            return
        body = {"user_id": user_id, "user_role": role, "auto_create_key": False}
        self._http.post("/user/new", json=body).raise_for_status()

    def generate_user_key(self, user_id: str, alias: str, **limits: Any) -> str:
        """A key acting as the user (and with its role), not as a team."""
        response = self._http.post("/key/generate", json={"user_id": user_id, "key_alias": alias, **limits})
        return str(response.raise_for_status().json()["key"])

    def daily_activity(
        self, of: Literal["team", "customer"], start: date, end: date, team_ids: Sequence[str] = ()
    ) -> list[DailyActivity]:
        """Requests, tokens and spend per UTC day from start to end (inclusive), by team or by end user
        ("customer" in LiteLLM's terms), with each one's keys. One call covers the whole range.

        The keys are only the range's top ones by spend, KEY_LIMIT of them, so they may not add up to
        their team's or end user's total.
        """
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "api_key_limit": str(KEY_LIMIT)}
        if team_ids:
            params["team_ids"] = ",".join(team_ids)
        found = self._http.get(f"/{of}/daily/activity/aggregated", params=params).raise_for_status().json()
        return [DailyActivity.model_validate(day) for day in found["results"]]

    def update_key(self, key: str, **limits: Any) -> None:
        self._http.post("/key/update", json={"key": key, **limits}).raise_for_status()

    def delete_key(self, key: str) -> None:
        """Best effort, like `delete_key_alias`: a key that is already gone isn't an error."""
        self._http.post("/key/delete", json={"keys": [key]})

    def delete_key_alias(self, alias: str) -> None:
        self._http.post("/key/delete", json={"key_aliases": [alias]})


class Gateway:
    def __init__(self, tunnels: Tunnels, kube: Kube, credentials: Credentials) -> None:
        self._tunnels = tunnels
        self._kube = kube
        self._credentials = credentials

    @property
    def base_url(self) -> str:
        return self._tunnels.url(GATEWAY)

    def require(self, wait_s: float = 10, health: str = "liveliness") -> None:
        """Return once the gateway answers its health check, or raise.

        `health="readiness"` also waits for the gateway's database, which the management API needs.
        """
        tunnel = self._tunnels.forward(GATEWAY)
        start = time.monotonic()
        last_reconnect = start
        waiting = False
        while True:
            try:
                httpx.get(f"{tunnel.url}/health/{health}", timeout=3).raise_for_status()
                return
            except httpx.HTTPError as error:
                now = time.monotonic()
                if now - start > wait_s:
                    raise LabError(
                        f"the gateway didn't answer within {wait_s:.0f}s ({type(error).__name__}); "
                        f"check `{self._kube.command_line('get', 'pods', namespace=GATEWAY.namespace)}`"
                    ) from error
                if not waiting:
                    report.progress(f"  (waiting up to {wait_s:.0f}s for the gateway to answer)")
                    waiting = True
                if now - last_reconnect > RECONNECT_AFTER_S:
                    tunnel.restart()
                    last_reconnect = now
                time.sleep(1)

    def after_redeploy(self, wait_s: float = 90, old_pods_timeout_s: float = 120) -> None:
        """Return once a redeployed gateway answers from a live pod.

        `helm --wait` returns once the new pods are Ready, while old ones may still be shutting down,
        and a port-forward pins one pod: it can land on a dying one that accepts connections but never
        answers. So wait until only live pods remain, then move the port-forward and check it answers.
        """
        deadline = time.monotonic() + old_pods_timeout_s
        while any(pod.terminating for pod in self.pods(include_terminating=True)):
            if time.monotonic() > deadline:
                raise LabError("old gateway pods still terminating")
            time.sleep(2)
        self._tunnels.forward(GATEWAY).restart()
        self.require(wait_s=wait_s, health="readiness")

    def client(self, key: str, timeout_s: float | None = None) -> openai.OpenAI:
        """OpenAI SDK pointed at the gateway. No SDK retries: the probes show raw behaviour."""
        return openai.OpenAI(
            base_url=f"{self.base_url}/v1", api_key=key, max_retries=0, timeout=timeout_s or openai.DEFAULT_TIMEOUT
        )

    def client_as(self, env_var: str, timeout_s: float | None = None) -> openai.OpenAI:
        """`client` with the key the platform's credentials hold in `env_var`."""
        return self.client(self._credentials.get(env_var), timeout_s)

    @contextmanager
    def admin(self) -> Generator[GatewayAdmin, None, None]:
        master_key = self._credentials.get(MASTER_KEY_ENV)
        self.require(health="readiness")
        headers = {"Authorization": f"Bearer {master_key}"}
        with httpx.Client(base_url=self.base_url, headers=headers, timeout=30) as http:
            yield GatewayAdmin(http)

    @contextmanager
    def temporary_key(self, purpose: str, team: str, **limits: Any) -> Generator[str, None, None]:
        """A fresh virtual key for one probe run, deleted afterwards.

        Probes that burn through budgets or rate limits get their own key, so re-running
        them never depends on (or exhausts) the long-lived keys from the teams step. It expires
        within the hour, in case the CLI is killed before it can delete it.
        """
        with self.admin() as admin:
            alias = f"{purpose}-{uuid.uuid4().hex[:6]}"
            key = admin.generate_key(admin.team_id(team), alias, duration="1h", **limits)
            try:
                yield key
            finally:
                try:
                    admin.delete_key(key)
                except httpx.TransportError:  # don't hide why the probe stopped behind this
                    report.warning(f"couldn't delete the probe's key {alias}; the LiteLLM UI lists it under Keys")

    def pods(self, include_terminating: bool = False) -> list[Pod]:
        found = self._kube.kubectl_json("get", "pods", "-l", GATEWAY_POD_LABELS, namespace=GATEWAY.namespace)
        pods = [Pod.model_validate(pod) for pod in found["items"]]
        return pods if include_terminating else [pod for pod in pods if not pod.terminating]
