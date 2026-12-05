"""Ollama's registry, asked from this machine: what a model weighs before anyone pulls it.

It answers the manifest `ollama pull` itself downloads first, which lists every layer and its size. The registry
has no search: https://ollama.com/library is where to browse.
"""

import httpx

from llm_bonsai.errors import LabError
from llm_bonsai.models.ollama import Manifest

REGISTRY = "registry.ollama.ai"
MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"


def manifest_url(model: str) -> str:
    """Where a tag's manifest is: qwen2.5:3b → registry.ollama.ai/v2/library/qwen2.5/manifests/3b. A first part with
    a dot or a port is another registry (hf.co/...); a bare name is in the library namespace."""
    first, _, rest = model.partition("/")
    host, path = (first, rest) if rest and ("." in first or ":" in first) else (REGISTRY, model)
    name, _, tag = path.rpartition(":") if ":" in path else (path, "", "latest")
    if "/" not in name:
        name = f"library/{name}"
    return f"https://{host}/v2/{name}/manifests/{tag}"


class NotInRegistry(LabError):
    """The registry answered, and has no such tag: unlike a registry this machine can't reach, Ollama can't pull it
    either."""


def manifest(model: str) -> Manifest:
    url = manifest_url(model)
    try:
        response = httpx.get(url, headers={"Accept": MANIFEST}, timeout=15, follow_redirects=True)
    except httpx.TransportError as error:
        raise LabError(f"couldn't reach {httpx.URL(url).host} to look {model} up: {error}") from error
    if response.status_code == 404:
        raise NotInRegistry(
            f"no model {model} in Ollama's registry: check the name and its tag on https://ollama.com/library"
        )
    if response.is_error:
        raise LabError(f"{httpx.URL(url).host} answered HTTP {response.status_code} for {model}")
    return Manifest.model_validate(response.json())
