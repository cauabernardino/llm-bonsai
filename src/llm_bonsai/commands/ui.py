"""`llm-bonsai ui`: the platform's web pages, forwarded to this machine until Ctrl-C, or served by its ingress."""

import threading

import typer
from rich.table import Column, Table
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients.tunnels import port_in_use
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.core.install.ingress import CA_FILE
from llm_bonsai.core.pages import (
    Page,
    domain_warning,
    ingress_installed,
    installed_langfuse_url,
    login_mismatch,
    pages,
    prometheus_installed,
)
from llm_bonsai.errors import LabError

LOGINS = "Logins name the platform's credentials: `llm-bonsai credentials show NAME` prints one."


def command(ctx: typer.Context) -> None:
    """Serve Langfuse, the LiteLLM UI and, if installed, Prometheus to your browser, until Ctrl-C.

    They are served on localhost, on the ports in the lab config (default 3000, 4000 and 9090). When the
    lab host publishes the platform, its ingress serves them already, and this lists where.
    """
    lab = lab_of(ctx)
    kube, access = lab.kube, lab.access
    selected = pages(access, prometheus_installed(kube))
    warnings = [domain_warning(access), login_mismatch(installed_langfuse_url(kube), access.langfuse_url)]
    if access.network and not ingress_installed(kube):
        warnings.append("the platform has no ingress yet; run `llm-bonsai setup ingress`")
    for warning in warnings:
        if warning:
            report.line(("warning: ", "bold yellow"), warning)
    if access.network:
        report.console.print(pages_table(selected, f"Served by the platform's ingress{on_lab_host(lab)}"))
        report.note(LOGINS)
        ca = lab.location.home / CA_FILE
        if ca.is_file():
            report.note(f"Signed by the platform's CA: trust {ca} where you open them.")
        return
    busy = [page.port for page in selected if port_in_use(page.port)]
    if busy:
        raise LabError(f"port {' and '.join(map(str, busy))} already in use (an old `kubectl port-forward`?)")
    try:
        for page in selected:
            lab.tunnels.forward(page.service, page.port)  # closed with the `Lab` when the command ends
        report.console.print(pages_table(selected, "Forwarded to this machine"))
        report.note(LOGINS)
        report.note("Ctrl-C closes them.")
        threading.Event().wait()
    except KeyboardInterrupt:
        report.note("\nclosed")


def pages_table(selected: list[Page], title: str) -> Table:
    """Each page with its URL, and its login on a line of its own: the URL is for copying, so it's never cut short."""
    url = Column("URL and login", no_wrap=True, min_width=max(len(page.url) for page in selected))
    name = Column("", no_wrap=True, min_width=max(len(page.name) for page in selected))
    found = report.table(name, url, title=title)
    for page in selected:
        found.add_row(Text(page.name, style="bold"), Text(page.url).append(f"\n{page.login}", style="dim"))
    return found
