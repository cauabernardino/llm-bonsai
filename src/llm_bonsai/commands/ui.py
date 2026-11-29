"""`llm-bonsai ui`: the lab's web pages forwarded to this machine, until Ctrl-C."""

import threading

import typer
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients.tunnels import PortForward, port_in_use
from llm_bonsai.commands.context import lab_of
from llm_bonsai.config import lab_config
from llm_bonsai.core.errors import LabError
from llm_bonsai.core.pages import installed_langfuse_url, login_mismatch, pages, prometheus_installed


def command(ctx: typer.Context) -> None:
    """Open Langfuse, the LiteLLM UI and, if installed, Prometheus in the browser, until Ctrl-C.

    They are served on the domain and ports in the lab config (default localhost:3000, :4000 and :9090).
    """
    lab = lab_of(ctx)
    kube, access = lab.kube, lab.config.access
    selected = pages(access, prometheus_installed(kube))
    busy = [page.port for page in selected if port_in_use(page.port)]
    if busy:
        raise LabError(f"port {' and '.join(map(str, busy))} already in use (an old `kubectl port-forward`?)")
    for warning in (
        lab_config.domain_warning(access.domain),
        login_mismatch(installed_langfuse_url(kube), access.langfuse_url),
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
