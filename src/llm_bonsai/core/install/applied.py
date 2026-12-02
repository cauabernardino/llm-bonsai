"""What each setup step that follows the lab config last applied, recorded in the cluster.

Each such step records the inputs it applied (Ollama's values, the gateway's model list, Langfuse's URL, the
ingress's domain, the planned teams) as canonical JSON, under its name in one ConfigMap. `apply` compares them
with what the lab config and the lab host ask for now, and reruns only the steps that differ. Every machine
that drives the platform reads the same record, so a step run from one machine counts on all of them.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from llm_bonsai.clients.kube import Kube

NAMESPACE = "kube-system"
CONFIGMAP = "llm-bonsai-applied"


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def recorded(kube: Kube) -> dict[str, str]:
    return kube.configmap_data(NAMESPACE, CONFIGMAP) or {}


def record(kube: Kube, step: str, value: object) -> None:
    kube.patch_configmap(NAMESPACE, CONFIGMAP, {step: canonical(value)})


def forget(kube: Kube, step: str | None = None) -> None:
    """One step's record, when what it applied no longer follows the lab config; or all of them, with the platform."""
    if step is None:
        kube.kubectl("delete", "configmap", CONFIGMAP, "--ignore-not-found", namespace=NAMESPACE)
        # The lab config stays shared: it's the file to set the platform up again with, not a record of what runs.
    elif step in recorded(kube):
        kube.patch_configmap(NAMESPACE, CONFIGMAP, {step: None})


# The lab config itself, as last applied: every workstation reads it, so they share one lab config.
CONFIG_CONFIGMAP = "llm-bonsai-lab-config"


@dataclass(frozen=True)
class SharedConfig:
    text: str  # bonsai.toml as it was, comments and all; empty for the built-in defaults
    by: str  # the workstation that applied it, or "the lab host"
    at: str  # ISO 8601, UTC


def shared_config(kube: Kube) -> SharedConfig | None:
    data = kube.configmap_data(NAMESPACE, CONFIG_CONFIGMAP)
    if data is None:
        return None
    return SharedConfig(data.get("bonsai.toml", ""), data.get("applied-by", "?"), data.get("applied-at", "?"))


def share_config(kube: Kube, text: str, by: str) -> None:
    """After a step applied this lab config: the copy every other workstation compares its own with."""
    at = datetime.now(UTC).replace(microsecond=0).isoformat()
    kube.patch_configmap(NAMESPACE, CONFIG_CONFIGMAP, {"bonsai.toml": text, "applied-by": by, "applied-at": at})
