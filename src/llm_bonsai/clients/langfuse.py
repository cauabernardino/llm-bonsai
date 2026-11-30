"""Langfuse: the public API for reading traces back, and the Python SDK for writing them.

Both go through a port-forward opened on first use. The SDK is built on first use too,
and shut down (flushing what it buffered) before that port-forward closes.
"""

import logging
import time
import urllib.parse
import uuid
from collections.abc import Callable

import httpx
import langfuse as lf
from langfuse.api import NotFoundError
from langfuse.model import ChatPromptClient

from llm_bonsai.catalog import LANGFUSE, LANGFUSE_PROJECT_ID
from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.tunnels import Tunnels
from llm_bonsai.models.langfuse import Observation

FIELDS = "core,basic,usage,model,prompt,metadata"


def find_prompt(sdk: lf.Langfuse, name: str, label: str) -> ChatPromptClient | None:
    """The chat prompt's version with `label`, or None.

    No retries and no SDK warning: a 404 is expected on the first run, not a network blip.
    """
    logger = logging.getLogger("langfuse")
    level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        return sdk.get_prompt(name, label=label, type="chat", cache_ttl_seconds=0, max_retries=0)
    except NotFoundError:
        return None
    finally:
        logger.setLevel(level)


def run_id(prefix: str) -> str:
    """A unique user id for one run; it is how a run's traces are found again."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class Langfuse:
    def __init__(self, tunnels: Tunnels, credentials: Credentials, ui_url: str) -> None:
        self._tunnels = tunnels
        self._credentials = credentials
        self.ui_url = ui_url
        self._project_url = f"{ui_url}/project/{LANGFUSE_PROJECT_ID}"
        self._sdk: lf.Langfuse | None = None

    # Links for the browser, which reaches Langfuse through `llm-bonsai ui`, not this command's tunnel.
    def trace_url(self, trace_id: str) -> str:
        return f"{self._project_url}/traces/{trace_id}"

    def session_url(self, session_id: str) -> str:
        return f"{self._project_url}/sessions/{session_id}"

    def experiments_url(self, baseline: str, *compared: str) -> str:
        """One experiment's results, or several side by side (the UI's own `baseline` + `c` parameters)."""
        query = urllib.parse.urlencode([("baseline", baseline), *(("c", other) for other in compared)])
        return f"{self._project_url}/experiments/results?{query}"

    @property
    def base_url(self) -> str:
        return self._tunnels.url(LANGFUSE)

    @property
    def sdk(self) -> lf.Langfuse:
        if self._sdk is None:
            # Everything explicit: the SDK would otherwise read LANGFUSE_*/OTEL_* settings from the shell.
            self._sdk = lf.Langfuse(
                public_key=self._credentials.get("LANGFUSE_PUBLIC_KEY"),
                secret_key=self._credentials.get("LANGFUSE_SECRET_KEY"),
                base_url=self.base_url,
                tracing_enabled=True,
                sample_rate=1.0,
                environment="default",
                timeout=10,
            )
        return self._sdk

    def close(self) -> None:
        if self._sdk is not None:
            self._sdk.shutdown()
            self._sdk = None

    def observations(self, **params: str) -> list[Observation]:
        """One read of /api/public/v2/observations, newest first."""
        auth = (self._credentials.get("LANGFUSE_PUBLIC_KEY"), self._credentials.get("LANGFUSE_SECRET_KEY"))
        with httpx.Client(base_url=self.base_url, auth=auth, timeout=10) as client:
            found = client.get("/api/public/v2/observations", params={"fields": FIELDS, **params})
        return [Observation.model_validate(data) for data in found.raise_for_status().json()["data"]]

    def _poll(
        self, params: dict[str, str], done: Callable[[list[Observation]], bool], deadline_s: float
    ) -> list[Observation]:
        """Poll until `done(observations)`; ingestion is asynchronous. Returns the last read either way."""
        stop = time.monotonic() + deadline_s
        while True:
            observations = self.observations(**params)
            if done(observations) or time.monotonic() > stop:
                return observations
            time.sleep(2)

    def wait_for_generations(
        self, user_id: str, at_least: int = 1, deadline_s: float = 60, **filters: str
    ) -> list[Observation]:
        """Poll until `at_least` generations by `user_id` exist, or raise TimeoutError.

        Langfuse v4 serves reads from /api/public/v2/observations. Its `tags` filter is
        ignored, so runs are told apart by a unique user id instead.
        """
        params = {"type": "GENERATION", "userId": user_id, **filters}
        found = self._poll(params, lambda observations: len(observations) >= at_least, deadline_s)
        if len(found) < at_least:
            raise TimeoutError(
                f"fewer than {at_least} generations in Langfuse for user {user_id} after {deadline_s:.0f}s"
            )
        return found

    def wait_for_trace(
        self, trace_id: str, done: Callable[[list[Observation]], bool], deadline_s: float = 60
    ) -> list[Observation]:
        """Every observation in a trace, once `done` says all the expected ones arrived (or the deadline passed)."""
        return self._poll({"traceId": trace_id}, done, deadline_s)
