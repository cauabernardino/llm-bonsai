"""The lab's web pages: Langfuse, the LiteLLM UI and Prometheus, and the URLs they're served on."""

import json
import socket
from dataclasses import dataclass

from llm_bonsai.catalog import GATEWAY, LANGFUSE, PROMETHEUS, PROMETHEUS_PASSWORD_ENV, PROMETHEUS_USER
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.access import Access
from llm_bonsai.config.lab_config import PAGES
from llm_bonsai.core.install.infra import LANGFUSE as LANGFUSE_CHART
from llm_bonsai.errors import LabError
from llm_bonsai.models.lab import Service


@dataclass(frozen=True)
class Page:
    service: Service
    port: int  # where `ui` forwards it, with local exposure
    name: str
    url: str
    login: str


def pages(access: Access, prometheus: bool) -> list[Page]:
    """The lab's pages, on the lab config's domain and ports. `ui` forwards the local ones to fixed ports,
    unlike the commands' own tunnels, because Langfuse's login only works on the URL it was installed with."""
    ports = access.ports
    prometheus_login = "no login"
    if access.network:
        prometheus_login = f"user {PROMETHEUS_USER}, password `credentials show {PROMETHEUS_PASSWORD_ENV}`"
    found = [
        Page(
            LANGFUSE,
            ports.langfuse,
            "Langfuse",
            access.langfuse_url,
            "`credentials show LANGFUSE_INIT_USER_EMAIL` / `…_PASSWORD`",
        ),
        Page(
            GATEWAY,
            ports.gateway,
            "LiteLLM UI",
            access.url("gateway", "/ui"),
            "user admin, password `credentials show LITELLM_MASTER_KEY`",
        ),
    ]
    if prometheus:
        found.append(
            Page(
                PROMETHEUS,
                ports.prometheus,
                "Prometheus",
                access.url("prometheus"),
                f"{prometheus_login}; Status → Targets lists the gateway pods",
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


def ingress_installed(kube: Kube) -> bool:
    found = kube.kubectl("get", "ingress", "langfuse", "--ignore-not-found", "-o", "name", namespace=LANGFUSE.namespace)
    return bool(found)


def prometheus_installed(kube: Kube) -> bool:
    found = kube.kubectl(
        "get", "service", PROMETHEUS.name, "--ignore-not-found", "-o", "name", namespace=PROMETHEUS.namespace
    )
    return bool(found)


def resolves(name: str) -> bool:
    """Whether `name` resolves on this machine."""
    try:
        socket.getaddrinfo(name, None)
    except socket.gaierror:
        return False
    return True


def domain_warning(access: Access) -> str | None:
    """Why the lab's pages can't be reached from this machine, if they can't."""
    if not access.network:
        return None  # localhost, where `ui` forwards
    # The pages are on their hosts, and the Kubernetes API that `config export` points at is on the domain.
    names = [access.host(page) for page in PAGES] + [access.domain]
    unresolved = [name for name in names if not resolves(name)]
    if not unresolved:
        return None
    return f"not resolved on this machine: {', '.join(unresolved)}. Point them at the lab host."
