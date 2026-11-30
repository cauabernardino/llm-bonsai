"""The `llm-bonsai` command: the root app, which registers every command and turns failures into messages.

`setup` builds the lab, `status` shows its pods, `usage` its traffic, `probe` pokes it, `eval` scores
your own suites, `ui` serves its web pages, `config` shows how it's configured, `teardown` removes it.
"""

import signal
import sys
from types import FrameType
from typing import Annotated, TypeGuard

import httpx
import openai
import typer

from llm_bonsai import __version__, report
from llm_bonsai.clients import shell
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands import chat, config, evals, probe, setup, status, teardown, ui, usage
from llm_bonsai.config.location import LabLocation, stranded_checkout, stranded_message
from llm_bonsai.core.remote import remote_env_note
from llm_bonsai.errors import LabError

EPILOG = """\
New lab: `llm-bonsai setup preflight`, `setup cluster`, `setup all`, then `probe smoke`.

`LLM_BONSAI_HOME` moves the lab home (`.env`, `bonsai.toml`, `evals/`); `LLM_BONSAI_CONTEXT` picks another kube
context. Docs: https://github.com/cauabernardino/llm-bonsai
"""

app = typer.Typer(
    rich_markup_mode="markdown",
    help="A real GenAI platform, deliberately kept tiny: LiteLLM, Ollama, Langfuse and Prometheus on Kubernetes.",
    epilog=EPILOG,
    no_args_is_help=True,
    # Locals in tracebacks would print API keys and passwords.
    pretty_exceptions_show_locals=False,
)
BUILD, LOOK, TRY = "Build the lab", "Look at it", "Try things"
app.add_typer(setup.app, name="setup", rich_help_panel=BUILD)
app.add_typer(config.app, name="config", rich_help_panel=BUILD)
app.command("teardown", rich_help_panel=BUILD)(teardown.command)
app.command("status", rich_help_panel=LOOK)(status.command)
app.command("usage", rich_help_panel=LOOK)(usage.command)
app.command("ui", rich_help_panel=LOOK)(ui.command)
app.add_typer(probe.app, name="probe", rich_help_panel=TRY)
app.add_typer(evals.app, name="eval", rich_help_panel=TRY)
app.command("chat", rich_help_panel=TRY)(chat.command)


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
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose", "-v", envvar="LLM_BONSAI_VERBOSE", help="Echo every kubectl, helm and minikube call to stderr."
        ),
    ] = False,
) -> None:
    shell.verbose = verbose
    lab = Lab(LabLocation.from_environment())
    stranded = stranded_checkout(lab.location.home)
    if stranded and not ctx.resilient_parsing and "--help" not in sys.argv:
        # On stderr: some output is meant to be saved (`config show --format toml`).
        report.err_console.print(
            f"note: {stranded_message(stranded, lab.location.home)}.", style="yellow", soft_wrap=True
        )
    # Closed when the command finishes, fails or is interrupted: that is what closes its port-forwards.
    ctx.obj = ctx.with_resource(lab)
    ctx.call_on_close(lambda: note_remote_env(lab))


def note_remote_env(lab: Lab) -> None:
    note = remote_env_note(lab.location, lab.env.changed, lab.env.path)
    if note:
        report.line(("note: ", "bold yellow"), note)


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


def unreachable(error: httpx.TransportError | openai.APIConnectionError) -> str:
    # openai's message is always "Connection error.": the httpx error it wraps says what failed.
    # A timeout's message can be empty.
    detail = str(error.__cause__ or error) or type(error).__name__
    return f"no answer from the lab ({detail}); `llm-bonsai status` shows whether a pod is down or restarting"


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
    except (httpx.TransportError, openai.APIConnectionError) as error:
        report.error(unreachable(error))
        sys.exit(1)
