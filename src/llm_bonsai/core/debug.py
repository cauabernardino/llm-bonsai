"""`debug bundle`: what an issue about the platform needs, in one tarball, and none of its credentials.

It holds the platform's workloads as the API server has them (env values redacted, no Secrets), the events and logs
of its namespaces, the Helm releases, what `apply` recorded and the versions involved. What can't be read becomes a
line in errors.txt rather than ending the bundle: a broken platform is when it's wanted.
"""

import io
import json
import os
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast

from llm_bonsai import __version__
from llm_bonsai.catalog import COMPONENTS, INGRESS_NAMESPACE
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.host_config import FACTS_CONFIGMAP
from llm_bonsai.core.install import applied
from llm_bonsai.core.install.infra import PROVIDER_KEYS_CHECKSUM
from llm_bonsai.core.status import document, snapshot
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Pod

NAMESPACES = sorted({component.namespace for component in COMPONENTS} | {INGRESS_NAMESPACE})
# Secrets and ConfigMaps stay out, but for llm-bonsai's own records (applied.json): they're where credentials live.
KINDS = "deployments,statefulsets,daemonsets,jobs,pods,services,persistentvolumeclaims,ingresses"
LOG_LINES = 2000  # per container
REDACTED = "<redacted>"
# kubectl apply's copy of an object, env values and all.
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"

README = f"""\
A debug bundle from llm-bonsai {__version__}.

status.json      what `llm-bonsai status --format json` shows
versions.json    llm-bonsai, kubectl and helm, and the version that applied the platform
applied.json     what each `apply` step last applied (credentials by checksum), the shared lab config (bonsai.toml,
                 comments and all) and what the lab host publishes: llm-bonsai's own ConfigMaps
helm.json        the Helm releases
nodes.json       the node
<namespace>/     objects.json (the workloads, env values redacted), events.txt, and logs/<pod>/<container>.log
                 (.previous.log: before the container last restarted), the last {LOG_LINES} lines of each
errors.txt       what couldn't be read

No Secrets are in it, nor ConfigMaps but llm-bonsai's own; environment values are replaced with {REDACTED}, and
checksum annotations left out. The logs are the components' own output: read them before you share the bundle.
"""


def redact(value: object) -> object:
    """A copy of API objects with every container's env values replaced, kubectl apply's copy of each object (which
    repeats them) dropped, and managedFields left out as noise."""
    if isinstance(value, list):
        return [redact(item) for item in cast(list[object], value)]
    if not isinstance(value, dict):
        return value
    found: dict[str, object] = {}
    for key, item in cast(dict[str, object], value).items():
        if key == "managedFields":
            continue
        if key == "env" and isinstance(item, list):
            found[key] = [hidden(var) for var in cast(list[object], item)]
        elif key == "annotations" and isinstance(item, dict):
            found[key] = {name: note for name, note in cast(dict[str, object], item).items() if not fingerprint(name)}
        else:
            found[key] = redact(item)
    return found


def fingerprint(annotation: str) -> bool:
    """kubectl apply's copy of the object, which repeats its env values, and the checksums charts and the litellm step
    put on pods: one-way, but enough to confirm a guessed key."""
    return annotation in (LAST_APPLIED, PROVIDER_KEYS_CHECKSUM) or annotation.startswith("checksum/")


def hidden(var: object) -> object:
    """An env var with its value replaced; one read from a Secret or a field names only where from, and stays."""
    if not isinstance(var, dict):
        return var
    fields = cast(dict[str, object], var)
    return {**fields, "value": REDACTED} if "value" in fields else fields


def containers(pod: dict[str, Any]) -> list[tuple[str, int]]:
    """Each container of a pod, init ones first, and how often it restarted."""
    spec, status = pod.get("spec", {}), pod.get("status", {})
    restarts = {
        c.get("name"): c.get("restartCount", 0)
        for c in status.get("initContainerStatuses", []) + status.get("containerStatuses", [])
    }
    names = [c["name"] for c in spec.get("initContainers", []) + spec.get("containers", [])]
    return [(name, restarts.get(name, 0)) for name in names]


@dataclass
class Bundle:
    """Files by their path in the tarball, and what couldn't be read."""

    files: dict[str, bytes] = field(default_factory=dict[str, bytes])
    errors: list[str] = field(default_factory=list[str])

    def add(self, path: str, read: Callable[[], object]) -> None:
        try:
            content = read()
        except Exception as error:  # a broken platform is when a bundle is wanted: one bad read mustn't end it
            self.errors.append(f"{path}: {' '.join(str(error).split()) or type(error).__name__}")
            return
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        self.files[path] = text.encode()


def ignore(namespace: str) -> None:
    pass


def gather(kube: Kube, on_namespace: Callable[[str], None] = ignore) -> Bundle:
    """Everything the bundle holds, read from the cluster. `on_namespace` hears of each namespace as it starts."""
    bundle = Bundle()
    bundle.add("README.txt", lambda: README)
    bundle.add("status.json", lambda: {"context": kube.location.kube_context, **document(snapshot(kube), None)})
    bundle.add("versions.json", lambda: versions(kube))
    bundle.add("applied.json", lambda: {
        "steps": {step: json.loads(record) for step, record in applied.recorded(kube).items()},
        "applied_by": applied.applied_by(kube),
        "lab_config": kube.configmap_data(applied.NAMESPACE, applied.CONFIG_CONFIGMAP),
        "lab_host": kube.configmap_data(applied.NAMESPACE, FACTS_CONFIGMAP),
    })  # fmt: skip
    bundle.add("helm.json", lambda: json.loads(kube.helm("list", "--all-namespaces", "-o", "json")))
    bundle.add("nodes.json", lambda: redact(kube.kubectl_json("get", "nodes")))
    for namespace in NAMESPACES:
        on_namespace(namespace)
        gather_namespace(kube, namespace, bundle)
    return bundle


def versions(kube: Kube) -> dict[str, object]:
    return {
        "llm-bonsai": __version__,
        "applied_by": applied.applied_by(kube),
        "kubectl": json.loads(kube.kubectl("version", "-o", "json")),
        "helm": kube.helm("version", "--short").strip(),
    }


def gather_namespace(kube: Kube, namespace: str, bundle: Bundle) -> None:
    objects: dict[str, Any] = {}

    def read_objects() -> object:
        objects.update(cast(dict[str, Any], redact(kube.kubectl_json("get", KINDS, namespace=namespace))))
        return objects

    bundle.add(f"{namespace}/objects.json", read_objects)
    bundle.add(f"{namespace}/events.txt", lambda: kube.kubectl("get", "events", "-o", "wide", namespace=namespace))
    pods = [item for item in objects.get("items", []) if item.get("kind") == "Pod"]
    for pod in pods:
        name = Pod.model_validate(pod).name
        for container, restarts in containers(pod):
            path = f"{namespace}/logs/{name}/{container}"
            logs = ["logs", name, "-c", container, f"--tail={LOG_LINES}", "--timestamps"]
            bundle.add(f"{path}.log", partial(kube.kubectl, *logs, namespace=namespace))
            if restarts:
                bundle.add(f"{path}.previous.log", partial(kube.kubectl, *logs, "--previous", namespace=namespace))


def write(bundle: Bundle, path: Path) -> None:
    """The tarball, readable by its owner only: the logs are the components' own output. Its files sit in one folder
    named after it, so unpacking it doesn't scatter them."""
    files = dict(bundle.files)
    if bundle.errors:
        files["errors.txt"] = ("\n".join(bundle.errors) + "\n").encode()
    folder = path.name.removesuffix(".gz").removesuffix(".tgz").removesuffix(".tar") or "llm-bonsai-debug"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over a file already there
    except OSError as error:
        raise LabError(f"can't write {path}: {error.strerror}") from error
    try:
        with os.fdopen(descriptor, "wb") as out, tarfile.open(fileobj=out, mode="w:gz") as tar:
            now = time.time()
            for name, content in sorted(files.items()):
                entry = tarfile.TarInfo(f"{folder}/{name}")
                entry.size, entry.mtime, entry.mode = len(content), int(now), 0o600
                tar.addfile(entry, io.BytesIO(content))
    except OSError as error:
        path.unlink(missing_ok=True)  # half a bundle would only block the next try
        raise LabError(f"can't write {path}: {error.strerror or error}") from error
