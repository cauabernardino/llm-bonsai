"""What each step `apply` runs last applied, recorded in the cluster.

Each step records the inputs it applied (its manifests' and values files' hashes, its chart, its share of the lab
config, the credentials it uses by checksum) as canonical JSON, under its name in one ConfigMap. `apply` compares them
with what each step would apply now, and runs only the steps that differ. Every machine
that drives the platform reads the same record, so a step run from one machine counts on all of them.

Each record also stamps the version of the llm-bonsai that wrote it, kept apart from the steps' inputs so that
upgrading llm-bonsai alone reruns nothing. The stamp only goes up, so it's the newest version that applied anything.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from llm_bonsai import __version__
from llm_bonsai.clients.kube import Kube
from llm_bonsai.errors import LabError

NAMESPACE = "kube-system"
CONFIGMAP = "llm-bonsai-applied"
VERSION = "version"  # the stamp's key, next to the steps' names


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def recorded(kube: Kube) -> dict[str, str]:
    """Each step's record, by step name."""
    data = kube.configmap_data(NAMESPACE, CONFIGMAP) or {}
    data.pop(VERSION, None)
    return data


def record(kube: Kube, step: str, value: object) -> None:
    stamp = applied_by(kube)
    newest = stamp if stamp is not None and newer_than_this(stamp) else __version__
    kube.patch_configmap(NAMESPACE, CONFIGMAP, {step: canonical(value), VERSION: newest})


def applied_by(kube: Kube) -> str | None:
    """The version of llm-bonsai that last recorded a step; None before any did, or before 0.4 stamped them."""
    return (kube.configmap_data(NAMESPACE, CONFIGMAP) or {}).get(VERSION)


def refuse_if_newer_applied(kube: Kube) -> None:
    """Before installing over the platform: an older llm-bonsai would take it back to its own charts and manifests,
    under a gateway whose database a newer LiteLLM has already migrated."""
    stamp = applied_by(kube)
    if stamp is not None and newer_than_this(stamp):
        raise LabError(
            f"llm-bonsai {stamp} applied this platform, and this one is {__version__}: it would put back older "
            "charts and manifests. Upgrade it first: `uv tool upgrade llm-bonsai`"
        )


def newer_than_this(version: str) -> bool:
    """Whether `version`, as stamped, is a newer llm-bonsai than this one. Releases are X.Y.Z (release.yml), so
    comparing the leading numbers is enough; a stamp without them was never written by llm-bonsai."""
    theirs, ours = release_numbers(version), release_numbers(__version__)
    return theirs is not None and ours is not None and theirs > ours


def release_numbers(version: str) -> tuple[int, ...] | None:
    found = re.match(r"\d+(?:\.\d+)*", version)
    return tuple(int(part) for part in found.group().split(".")) if found else None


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
