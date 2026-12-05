"""Ollama's API, for what changes its models: pulls, deletions and loading one. Reads go through the API server
instead (`Kube.service_get`), so they need no port-forward.

It is reached through a port-forward opened on first use (see `tunnels`).
"""

import json
from collections.abc import Iterator

import httpx

from llm_bonsai.catalog import OLLAMA
from llm_bonsai.clients.tunnels import Tunnels
from llm_bonsai.errors import LabError
from llm_bonsai.models.ollama import PullProgress

# Loading a model reads it from disk into memory: seconds for a small one, more on a slow disk.
LOAD_TIMEOUT_S = 300


class Ollama:
    def __init__(self, tunnels: Tunnels) -> None:
        self._tunnels = tunnels

    def http(self) -> httpx.Client:
        """A client for Ollama's API through the port-forward; no read timeout, since a pull streams for minutes."""
        return httpx.Client(base_url=self._tunnels.url(OLLAMA), timeout=httpx.Timeout(30, read=None))

    def pull(self, model: str) -> Iterator[PullProgress]:
        """Download a model, saying how far it got as it goes. A download that stops partway resumes next time."""
        with self.http() as http, http.stream("POST", "/api/pull", json={"model": model}) as response:
            if response.is_error:
                response.read()
                raise LabError(f"Ollama refused to pull {model}: {error_of(response)}")
            for line in response.iter_lines():
                if not line.strip():
                    continue
                progress = PullProgress.model_validate_json(line)
                if progress.error:
                    raise LabError(f"Ollama couldn't pull {model}: {progress.error}")
                yield progress

    def delete(self, model: str) -> None:
        with self.http() as http:
            response = http.request("DELETE", "/api/delete", json={"model": model})
        if response.status_code == 404:
            raise LabError(f"Ollama has no model {model}: `llm-bonsai models ls` lists what it has")
        if response.is_error:
            raise LabError(f"Ollama refused to delete {model}: {error_of(response)}")

    def load(self, model: str) -> None:
        """Load a model into memory without generating anything: a generate request with no prompt."""
        with self.http() as http:
            response = http.post("/api/generate", json={"model": model}, timeout=LOAD_TIMEOUT_S)
        if response.is_error:
            raise LabError(f"Ollama couldn't load {model}: {error_of(response)}")


def error_of(response: httpx.Response) -> str:
    try:
        return str(json.loads(response.text).get("error") or response.text)
    except (ValueError, AttributeError):
        return response.text.strip() or f"HTTP {response.status_code}"
