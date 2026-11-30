"""What each setup step that follows the lab config last applied, recorded in the cluster.

Each such step records the inputs it applied (Ollama's values, the gateway's model list, Langfuse's URL, the
ingress's domain, the planned teams) as canonical JSON, under its name in one ConfigMap. `apply` compares them
with what the lab config and the lab host ask for now, and reruns only the steps that differ. Every machine
that drives the lab reads the same record, so a step run from one machine counts on all of them.
"""

import json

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
    """One step's record, when what it applied no longer follows the lab config; or all of them, with the lab."""
    if step is None:
        kube.kubectl("delete", "configmap", CONFIGMAP, "--ignore-not-found", namespace=NAMESPACE)
    elif step in recorded(kube):
        kube.patch_configmap(NAMESPACE, CONFIGMAP, {step: None})
