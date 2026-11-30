"""The lab's web pages: Langfuse, the LiteLLM UI and Prometheus, and the URLs they're served on."""

import ipaddress
import json
import socket
from dataclasses import dataclass

from llm_bonsai.catalog import GATEWAY, LANGFUSE, PROMETHEUS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.lab_config import Access
from llm_bonsai.core.install.infra import LANGFUSE as LANGFUSE_CHART
from llm_bonsai.errors import LabError
from llm_bonsai.models.lab import Service

# `kubectl port-forward` listens on exactly these, not on the rest of 127.0.0.0/8.
PORT_FORWARD_ADDRESSES = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}


@dataclass(frozen=True)
class Page:
    service: Service
    port: int
    name: str
    url: str
    login: str


def pages(access: Access, prometheus: bool) -> list[Page]:
    """What `ui` forwards, on the lab config's ports: fixed ones, unlike the commands' own tunnels,
    because Langfuse's login only works on the URL it was installed with."""
    ports = access.ports
    found = [
        Page(
            LANGFUSE, ports.langfuse, "Langfuse", access.langfuse_url, "LANGFUSE_INIT_USER_EMAIL / _PASSWORD from .env"
        ),
        Page(
            GATEWAY,
            ports.gateway,
            "LiteLLM UI",
            access.url(ports.gateway, "/ui"),
            "user admin, password LITELLM_MASTER_KEY from .env",
        ),
    ]
    if prometheus:
        found.append(
            Page(
                PROMETHEUS,
                ports.prometheus,
                "Prometheus",
                access.url(ports.prometheus),
                "no login; Status → Targets lists the gateway pods",
            )
        )
    return found


def login_mismatch(installed: str | None, configured: str) -> str | None:
    """Why logging in to Langfuse would fail, if the lab config moved it since `setup langfuse`."""
    if installed is None or installed == configured:
        return None
    return (
        f"Langfuse was installed for {installed}, but the lab config says {configured}: its login only works on "
        "the first. Run `llm-bonsai setup langfuse` to move it."
    )


def nextauth_url(helm_values: str) -> str | None:
    """The URL Langfuse was installed for, from `helm get values -o json` (`null` when there are none)."""
    try:
        url: object = json.loads(helm_values)["langfuse"]["nextauth"]["url"]
    except (KeyError, TypeError):
        return None
    return url if isinstance(url, str) else None


def installed_langfuse_url(kube: Kube) -> str | None:
    try:
        values = kube.helm("get", "values", LANGFUSE_CHART.release, "-n", LANGFUSE.namespace, "-o", "json")
    except LabError:
        return None  # not installed: the port-forward will say so
    return nextauth_url(values)


def prometheus_installed(kube: Kube) -> bool:
    found = kube.kubectl(
        "get", "service", PROMETHEUS.name, "--ignore-not-found", "-o", "name", namespace=PROMETHEUS.namespace
    )
    return bool(found)


def resolves_to_port_forwards(domain: str) -> bool | None:
    """Whether every address `domain` resolves to on this machine is one the port-forwards listen on;
    None if it doesn't resolve at all."""
    try:
        infos = socket.getaddrinfo(domain, None)
    except socket.gaierror:
        return None
    addresses = {ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos}
    return bool(addresses) and addresses <= PORT_FORWARD_ADDRESSES


def domain_warning(domain: str) -> str | None:
    """Why the lab's pages can't be reached on `domain`, if they can't."""
    if domain == "localhost" or domain.endswith(".localhost"):
        return None  # browsers resolve these to loopback themselves
    reachable = resolves_to_port_forwards(domain)
    if reachable:
        return None
    where = "doesn't resolve on this machine" if reachable is None else "resolves to an address `ui` doesn't listen on"
    return f"{domain} {where}; map it to 127.0.0.1 in /etc/hosts, the only address the lab listens on."
