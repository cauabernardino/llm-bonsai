"""The host config: `host.toml` in the lab host's lab home, the machine's side of the platform.

The lab config (`bonsai.toml`) describes the platform and is applied over the Kubernetes API from any workstation;
the host config describes the machine that runs it: how big its cluster is, whether it gets the GPU, and which
ports it publishes to other machines. Only `host up` on the lab host applies it, and only when it creates the
cluster. Without the file, the defaults apply: a cluster of 6 CPUs and 14 GiB, without a GPU, that publishes
nothing (local exposure).

`host up` records what it ran in the cluster (`facts_configmap`), so workstations know the cluster's size, GPU
and published ports without a copy of this file (see docs/adr/0003).
"""

import ipaddress
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BeforeValidator, Field, ValidationError, model_validator

from llm_bonsai.config.toml_file import Port, Table, keys_set, problem, upgraded
from llm_bonsai.errors import LabError

FILE_NAME = "host.toml"
VERSION = 1
# Where `host up` records the host's facts: kube-system lives as long as the cluster, and teardown keeps it.
FACTS_NAMESPACE = "kube-system"
FACTS_CONFIGMAP = "llm-bonsai-host"


Gpus = Literal["none", "nvidia"]


class Cluster(Table):
    """What `host up` gives minikube. The memory is a cap, not a reservation: the platform peaks ~9.5 GiB."""

    cpus: Annotated[int, Field(ge=2)] = 6
    memory_gib: Annotated[int, Field(ge=4)] = 14
    disk_gb: Annotated[int, Field(ge=20)] = 40
    gpus: Gpus = "none"  # "nvidia": the cluster gets the lab host's NVIDIA GPU, and Ollama runs on one


# Settings a cluster's record may lack: recorded only since a later llm-bonsai, so a missing one is its default.
LATER_CLUSTER_SETTINGS = {"gpus"}


# A DNS name: dot-separated labels of letters, digits and inner hyphens.
HOSTNAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*")


def lowercase(value: object) -> object:
    return value.lower() if isinstance(value, str) else value


def is_ip_address(domain: str) -> bool:
    try:
        ipaddress.ip_address(domain)
    except ValueError:
        return False
    return True


def network_name(domain: str) -> str:
    """A name every machine on the network resolves to the lab host, with its subdomains."""
    if len(domain) > 253 or not HOSTNAME.fullmatch(domain):
        raise ValueError("must be a host name such as 192-168-1-20.sslip.io")
    if domain == "localhost" or domain.endswith(".localhost"):
        raise ValueError(f"can't be {domain}: every machine resolves it to itself")
    if is_ip_address(domain):
        dashed = domain.replace(".", "-")
        raise ValueError(
            f"can't be an IP address: pages are served on langfuse.<domain> and its siblings. "
            f"Use a name, such as {dashed}.sslip.io"
        )
    return domain


Domain = Annotated[str, BeforeValidator(lowercase), AfterValidator(network_name)]


class Publish(Table):
    """Network exposure: the name the lab host is reached on, and the ports it publishes on every interface."""

    domain: Domain  # the Kubernetes API's name; the pages are on langfuse.<domain> and its siblings
    https: Port = 8443  # every page, through the ingress
    kubernetes: Port = 16443  # the Kubernetes API, for workstations

    @model_validator(mode="after")
    def different(self) -> Self:
        if self.https == self.kubernetes:
            raise ValueError(f"must be two different ports, not {self.https} twice")
        return self


class HostSettings(Table):
    """The machine's side of the platform. As recorded in the cluster, the memory and ports are what Docker shows;
    the CPUs and disk are minikube settings, which its docker driver doesn't enforce on Linux."""

    cluster: Cluster = Cluster()
    publish: Publish | None = None  # None: local exposure, nothing published

    def describe(self) -> str:
        """For people: 6 CPUs, 14 GiB and 40 GB; publishes HTTPS on 8443 and the Kubernetes API on 16443."""
        cluster = self.cluster
        parts = [f"{cluster.cpus} CPUs", f"{cluster.memory_gib} GiB", f"{cluster.disk_gb} GB"]
        if cluster.gpus == "nvidia":
            parts.append("the NVIDIA GPU")
        size = f"{', '.join(parts[:-1])} and {parts[-1]}"
        if self.publish is None:
            return f"{size}; publishes nothing (local exposure)"
        return (
            f"{size}; publishes HTTPS on {self.publish.https} and the Kubernetes API on {self.publish.kubernetes}, "
            f"as {self.publish.domain} (network exposure)"
        )

    def values(self) -> dict[str, str]:
        """Each setting by its dotted key: the ConfigMap's data, and `config show`'s rows."""
        found = {f"cluster.{key}": str(value) for key, value in self.cluster.model_dump().items()}
        if self.publish is not None:
            found |= {f"publish.{key}": str(value) for key, value in self.publish.model_dump().items()}
        return found


# Every key, in the file's order: publish's are missing from values() when nothing is published.
KEYS = [*(f"cluster.{key}" for key in Cluster.model_fields), *(f"publish.{key}" for key in Publish.model_fields)]


class Document(HostSettings):
    version: int


class HostConfig(HostSettings):
    path: Path | None = None  # None when there is no file and every value is a default
    set_in_file: frozenset[str] = frozenset()  # the dotted keys the file sets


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
    set_in_file = frozenset(keys_set(document) - {"version"})
    return HostConfig(cluster=document.cluster, publish=document.publish, path=path, set_in_file=set_in_file)


def facts_configmap(host: HostSettings) -> dict[str, Any]:
    """What `host up` ran, for workstations to read: the ConfigMap holding the host's facts."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": FACTS_CONFIGMAP, "namespace": FACTS_NAMESPACE},
        # Without a GPU, the record keeps 0.4.0's keys: workstations that old require exactly those.
        "data": {key: value for key, value in host.values().items() if (key, value) != ("cluster.gpus", "none")},
    }


def read_facts(configmap_data: Callable[[str, str], Mapping[str, str] | None]) -> HostSettings | None:
    """The host's facts, read with a client's `configmap_data(namespace, name)`."""
    return facts_from(configmap_data(FACTS_NAMESPACE, FACTS_CONFIGMAP))


def facts_from(data: Mapping[str, str] | None) -> HostSettings | None:
    """The host's facts from the ConfigMap's data; None for a cluster that has none (not set up by this version)."""
    if data is None:
        return None
    tables: dict[str, dict[str, str]] = {}
    for key, value in data.items():
        table, _, name = key.partition(".")
        tables.setdefault(table, {})[name] = value
    try:
        cluster = set(tables.get("cluster", {}))
        if not set(Cluster.model_fields) - LATER_CLUSTER_SETTINGS <= cluster <= set(Cluster.model_fields):
            raise ValueError("cluster needs every setting")
        if "publish" in tables and set(tables["publish"]) != set(Publish.model_fields):
            raise ValueError("publish needs a domain and both ports")
        return HostSettings.model_validate(tables, strict=False)  # lax: ConfigMap data is all strings
    except (ValueError, ValidationError) as error:
        raise LabError(
            f"the cluster's record of its lab host ({FACTS_NAMESPACE}/{FACTS_CONFIGMAP}) is unreadable ({error}); "
            "run `llm-bonsai host up` on the lab host to write it again"
        ) from None


STARTER = f"""\
# The host config for llm-bonsai: the machine that runs the platform's cluster. Workstations that drive the platform
# from elsewhere don't need it: `host up` records these values in the cluster for them.
# Every key is optional: a missing one keeps the default shown here. The cluster's size and ports apply
# to a new cluster only: `llm-bonsai host down`, then `host up` and `apply`. A new
# domain needs `host up` (to record it), then `apply`.
version = {VERSION}

[cluster]
# What minikube gets. The memory is a cap, not a reservation: the platform peaks around 9.5 GiB.
cpus = 6
memory_gib = 14
disk_gb = 40
# "nvidia" gives the cluster the lab host's NVIDIA GPU, for Ollama. It needs the driver and the NVIDIA
# Container Toolkit first: see docs/install.md#an-nvidia-gpu.
gpus = "none"

# Network exposure: uncomment to publish the platform to other machines on your network, through Docker on
# every interface: every page over HTTPS, and the Kubernetes API for workstations. See
# docs/install.md#a-lab-host-and-a-workstation first.
# [publish]
# The name every machine resolves to this one, its subdomains included (langfuse.<domain> and its
# siblings). sslip.io needs no setup: 192-168-1-20.sslip.io resolves to 192.168.1.20.
# domain = "192-168-1-20.sslip.io"
# https = 8443
# kubernetes = 16443
"""


def write_starter(home: Path, domain: str | None = None) -> Path:
    """A commented host.toml with every default, for the user to edit; never over an existing one. A `domain`
    turns on network exposure with it."""
    path = home / FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(STARTER if domain is None else published_starter(domain))
    return path


def checked_domain(domain: str) -> str:
    try:
        return network_name(domain)
    except ValueError as error:
        raise LabError(f"the domain {error}") from None


def published_starter(domain: str) -> str:
    checked_domain(domain)
    published = STARTER.replace("# [publish]\n", "[publish]\n")
    published = re.sub(r'^# domain = ".*"$', f'domain = "{domain}"', published, flags=re.MULTILINE)
    return published.replace("# https = ", "https = ").replace("# kubernetes = ", "kubernetes = ")
