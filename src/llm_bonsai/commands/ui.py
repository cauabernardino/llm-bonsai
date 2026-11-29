"""`llm-bonsai ui`: Langfuse, the LiteLLM UI and Prometheus forwarded to this machine, until Ctrl-C."""

import json
import threading
from dataclasses import dataclass

from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import GATEWAY, LANGFUSE, PROMETHEUS
from llm_bonsai.clients.tunnels import PortForward, port_in_use
from llm_bonsai.commands.setup.infra import LANGFUSE as LANGFUSE_CHART
from llm_bonsai.config import lab_config
from llm_bonsai.config.lab_config import Access
from llm_bonsai.errors import LabError
from llm_bonsai.lab import Lab
from llm_bonsai.models.lab import Service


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


def installed_langfuse_url(lab: Lab) -> str | None:
    try:
        values = lab.kube.helm("get", "values", LANGFUSE_CHART.release, "-n", LANGFUSE.namespace, "-o", "json")
    except LabError:
        return None  # not installed: the port-forward will say so
    return nextauth_url(values)


def run(lab: Lab) -> None:
    kube, access = lab.kube, lab.config.access
    prometheus = bool(
        kube.kubectl(
            "get", "service", PROMETHEUS.name, "--ignore-not-found", "-o", "name", namespace=PROMETHEUS.namespace
        )
    )
    selected = pages(access, prometheus)
    busy = [page.port for page in selected if port_in_use(page.port)]
    if busy:
        raise LabError(f"port {' and '.join(map(str, busy))} already in use (an old `kubectl port-forward`?)")
    for warning in (
        lab_config.domain_warning(access.domain),
        login_mismatch(installed_langfuse_url(lab), access.langfuse_url),
    ):
        if warning:
            report.line(("warning: ", "bold yellow"), warning)
    forwards = [PortForward(kube, page.service, page.port) for page in selected]
    try:
        for forward in forwards:
            forward.open()
        open_pages = report.table("", "URL", "log in", title="Forwarded to this machine")
        for page in selected:
            open_pages.add_row(Text(page.name, style="bold"), page.url, page.login)
        report.console.print(open_pages)
        report.note("Ctrl-C closes them.")
        threading.Event().wait()
    except KeyboardInterrupt:
        report.note("\nclosed")
    finally:
        for forward in forwards:
            forward.close()
