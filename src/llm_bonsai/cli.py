"""The `llm-bonsai` command: the root app, which registers every command and turns failures into messages.

`setup` builds the lab, `status` shows its pods, `usage` its traffic, `probe` pokes it, `eval` scores
your own suites, `ui` opens it in a browser, `config` shows how it's configured, `teardown` removes it.
"""

import signal
import sys
from types import FrameType
from typing import Annotated, TypeGuard

import httpx
import typer

from llm_bonsai import __version__, report
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands import chat, config, evals, probe, setup, status, teardown, ui, usage
from llm_bonsai.config.location import LabLocation
from llm_bonsai.errors import LabError

app = typer.Typer(
    help="A real GenAI platform, deliberately kept tiny: LiteLLM, Ollama, Langfuse and Prometheus on Kubernetes.",
    no_args_is_help=True,
    # Locals in tracebacks would print API keys and passwords.
    pretty_exceptions_show_locals=False,
)
app.add_typer(setup.app, name="setup")
app.add_typer(probe.app, name="probe")
app.add_typer(evals.app, name="eval")
app.command("status")(status.command)
app.command("usage")(usage.command)
app.command("ui")(ui.command)
app.add_typer(config.app, name="config")
app.command("chat")(chat.command)
app.command("teardown")(teardown.command)


def show_version(value: bool) -> None:
    if value:
        print(__version__)
        raise typer.Exit()


@app.callback()
def root(
    ctx: typer.Context,
    version: Annotated[
        bool, typer.Option("--version", callback=show_version, is_eager=True, help="Print the version and exit.")
    ] = False,
) -> None:
    # Closed when the command finishes, fails or is interrupted: that is what closes its port-forwards.
    ctx.obj = ctx.with_resource(Lab(LabLocation.from_environment()))


def exit_on_sigterm(signum: int, frame: FrameType | None) -> None:
    # A plain SIGTERM would kill the process without unwinding, leaving the port-forwards running.
    # Ignore any further ones (`uv run` forwards the signal it got too) so they can't interrupt the cleanup.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit(128 + signum)


def is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def describe(error: httpx.HTTPStatusError) -> str:
    """One line for a failed management API call. The path only: a query string could hold a key."""
    request, response = error.request, error.response
    try:
        detail: object = response.json()
    except ValueError:
        detail = response.text
    # LiteLLM nests its message as {"detail": {"error": …}} or {"error": {"message": …}}; Langfuse {"message": …}.
    while is_json_object(detail):
        field = next((f for f in ("error", "detail", "message") if f in detail), None)
        if field is None:
            break
        detail = detail[field]
    message = " ".join(str(detail).split())[:200]
    return f"{request.method} {request.url.host}{request.url.path} answered HTTP {response.status_code}: {message}"


def main() -> None:
    signal.signal(signal.SIGTERM, exit_on_sigterm)
    try:
        app()
    except LabError as error:
        report.error(str(error))
        sys.exit(1)
    except httpx.HTTPStatusError as error:
        report.error(describe(error))
        sys.exit(1)
