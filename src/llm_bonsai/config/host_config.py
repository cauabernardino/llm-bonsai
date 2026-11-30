"""The host config: `host.toml` in the lab host's lab home, the machine's side of the lab.

The lab config (`bonsai.toml`) describes the lab and is applied over the Kubernetes API from any workstation;
the host config describes the machine that runs it: how big its cluster is, and which ports it publishes to
other machines. Only `setup cluster` on the lab host applies it, and only when it creates the cluster. Without
the file, the defaults apply: a cluster of 6 CPUs and 14 GiB that publishes nothing (local exposure).

`setup cluster` records what it ran in the cluster (`facts_configmap`), so workstations know the cluster's size
and published ports without a copy of this file (see docs/adr/0003).
"""

import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import Field, ValidationError, model_validator

from llm_bonsai.config.toml_file import Port, Table, problem, upgraded
from llm_bonsai.errors import LabError

FILE_NAME = "host.toml"
VERSION = 1
# Where `setup cluster` records the host's facts: kube-system lives as long as the cluster, and teardown keeps it.
FACTS_NAMESPACE = "kube-system"
FACTS_CONFIGMAP = "llm-bonsai-host"


class Cluster(Table):
    """What `setup cluster` gives minikube. The memory is a cap, not a reservation: the lab peaks ~9.5 GiB."""

    cpus: Annotated[int, Field(ge=2)] = 6
    memory_gib: Annotated[int, Field(ge=4)] = 14
    disk_gb: Annotated[int, Field(ge=20)] = 40


class Publish(Table):
    """Network exposure: the ports the lab host publishes on every interface, through Docker."""

    https: Port = 8443  # every page, through the ingress
    kubernetes: Port = 16443  # the Kubernetes API, for workstations

    @model_validator(mode="after")
    def different(self) -> Self:
        if self.https == self.kubernetes:
            raise ValueError(f"must be two different ports, not {self.https} twice")
        return self


class HostSettings(Table):
    """The machine's side of the lab. As recorded in the cluster, the memory and ports are what Docker shows;
    the CPUs and disk are minikube settings, which its docker driver doesn't enforce on Linux."""

    cluster: Cluster = Cluster()
    publish: Publish | None = None  # None: local exposure, nothing published

    def describe(self) -> str:
        """For people: 6 CPUs, 14 GiB and 40 GB; publishes HTTPS on 8443 and the Kubernetes API on 16443."""
        size = f"{self.cluster.cpus} CPUs, {self.cluster.memory_gib} GiB and {self.cluster.disk_gb} GB"
        if self.publish is None:
            return f"{size}; publishes nothing (local exposure)"
        return (
            f"{size}; publishes HTTPS on {self.publish.https} and the Kubernetes API on {self.publish.kubernetes} "
            "(network exposure)"
        )


class Document(HostSettings):
    version: int


class HostConfig(HostSettings):
    path: Path | None = None  # None when there is no file and every value is a default


def load(home: Path) -> HostConfig:
    """The host config in `home`, or the defaults when there is no file."""
    path = home / FILE_NAME
    if not path.is_file():
        return HostConfig()
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise LabError(f"{path}: {error}") from error
    current, _ = upgraded(path, raw, VERSION, {})
    try:
        document = Document.model_validate(current)
    except ValidationError as error:
        raise problem(path, error, Document) from None
    return HostConfig(cluster=document.cluster, publish=document.publish, path=path)


def facts_configmap(host: HostSettings) -> dict[str, Any]:
    """What `setup cluster` ran, for workstations to read: the ConfigMap holding the host's facts."""
    data = {f"cluster.{key}": str(value) for key, value in host.cluster.model_dump().items()}
    if host.publish is not None:
        data |= {f"publish.{key}": str(value) for key, value in host.publish.model_dump().items()}
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": FACTS_CONFIGMAP, "namespace": FACTS_NAMESPACE},
        "data": data,
    }


def read_facts(configmap_data: Callable[[str, str], Mapping[str, str] | None]) -> HostSettings | None:
    """The host's facts, read with a client's `configmap_data(namespace, name)`."""
    return facts_from(configmap_data(FACTS_NAMESPACE, FACTS_CONFIGMAP))


def facts_from(data: Mapping[str, str] | None) -> HostSettings | None:
    """The host's facts from the ConfigMap's data; None for a cluster that has none (not set up by this version)."""
    if data is None:
        return None
    tables: dict[str, dict[str, int]] = {}
    try:
        for key, value in data.items():
            table, _, name = key.partition(".")
            tables.setdefault(table, {})[name] = int(value)
        if "publish" in tables and set(tables["publish"]) != set(Publish.model_fields):
            raise ValueError("publish needs both ports")
        return HostSettings.model_validate(tables)
    except (ValueError, ValidationError) as error:
        raise LabError(
            f"the cluster's record of its lab host ({FACTS_NAMESPACE}/{FACTS_CONFIGMAP}) is unreadable ({error}); "
            "run `llm-bonsai setup cluster` on the lab host to write it again"
        ) from None


STARTER = f"""\
# The host config for llm-bonsai: the machine that runs the lab's cluster. Workstations that drive the lab
# from elsewhere don't need it: `setup cluster` records these values in the cluster for them.
# Every key is optional: a missing one keeps the default shown here. Changes apply to a new cluster only:
# `llm-bonsai teardown --cluster`, then `setup cluster` and `setup all`.
version = {VERSION}

[cluster]
# What minikube gets. The memory is a cap, not a reservation: the lab peaks around 9.5 GiB.
cpus = 6
memory_gib = 14
disk_gb = 40

# Network exposure: uncomment to publish the lab to other machines on your network, through Docker on
# every interface: every page over HTTPS, and the Kubernetes API for workstations. See
# docs/configuration.md#network-access first; the domain is set in bonsai.toml.
# [publish]
# https = 8443
# kubernetes = 16443
"""


def write_starter(home: Path) -> Path:
    """A commented host.toml with every default, for the user to edit; never over an existing one."""
    path = home / FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(STARTER)
    return path
