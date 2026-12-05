"""The `llm-bonsai` command: the root app, which registers every command and turns failures into messages.

`host` makes the cluster on the lab host, `apply` installs the platform and keeps it up to date with its lab config,
`status` shows its pods, `logs` what they print, `debug bundle` gathers both for a bug report, `models` shows Ollama's
models, `usage` the traffic, `probe` pokes it, `eval` scores your own suites, `connect` points your own tools at it,
`ui` serves its web pages, `config` shows how it's configured, `credentials` its passwords and keys, `join` drives it
from another machine, `teardown` removes it.
"""

import signal
import sys
from types import FrameType
from typing import Annotated, NoReturn, TypeGuard

import httpx
import openai
import typer

from llm_bonsai import __version__, report
from llm_bonsai.clients import shell
from llm_bonsai.clients.lab import Lab
from llm_bonsai.commands import (
    apply,
    chat,
    config,
    connect,
    credentials,
    debug,
    evals,
    host,
    logs,
    models,
    probe,
    setup,
    status,
    teardown,
    ui,
    usage,
    workstations,
)
from llm_bonsai.config.location import LabLocation
from llm_bonsai.errors import LabError

EPILOG = """\
New platform: `llm-bonsai host check`, `host up`, `apply`, then `probe smoke`. To drive a platform on another machine:
`llm-bonsai join you@<lab host>`.

`LLM_BONSAI_HOME` moves the lab home (`bonsai.toml`, `evals/`, `kubeconfig`); `LLM_BONSAI_CONTEXT` picks another kube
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
BUILD, LOOK, TRY = "Build the platform", "Look at it", "Try things"
app.add_typer(host.app, name="host", rich_help_panel=BUILD)
app.command("apply", rich_help_panel=BUILD)(apply.command)
app.add_typer(setup.app, name="setup", hidden=True)  # 0.3's commands, gone in 0.5
app.add_typer(config.app, name="config", rich_help_panel=BUILD)
app.add_typer(credentials.app, name="credentials", rich_help_panel=BUILD)
app.command("join", rich_help_panel=BUILD)(workstations.join)
app.add_typer(workstations.app, name="workstations", rich_help_panel=BUILD)
app.command("teardown", rich_help_panel=BUILD)(teardown.command)
app.command("status", rich_help_panel=LOOK)(status.command)
app.command("usage", rich_help_panel=LOOK)(usage.command)
app.command("logs", rich_help_panel=LOOK)(logs.command)
app.add_typer(debug.app, name="debug", rich_help_panel=LOOK)
app.add_typer(models.app, name="models", rich_help_panel=LOOK)
app.command("ui", rich_help_panel=LOOK)(ui.command)
app.add_typer(probe.app, name="probe", rich_help_panel=TRY)
app.add_typer(evals.app, name="eval", rich_help_panel=TRY)
app.command("chat", rich_help_panel=TRY)(chat.command)
app.command("connect", rich_help_panel=TRY)(connect.command)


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
    # Closed when the command finishes, fails or is interrupted: that is what closes its port-forwards.
    ctx.obj = ctx.with_resource(lab)


# SIGTERM, or SIGHUP when the terminal closes, would kill the process without unwinding, leaving the port-forwards
# running.
EXIT_SIGNALS = [signal.SIGTERM, *([signal.SIGHUP] if sys.platform != "win32" else [])]


def exit_on_signal(signum: int, frame: FrameType | None) -> None:
    # Ignore any further ones (`uv run` forwards the signal it got too) so they can't interrupt the cleanup.
    for handled in EXIT_SIGNALS:
        signal.signal(handled, signal.SIG_IGN)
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
    return (
        f"{request.method} {request.url.host}{request.url.path} answered HTTP {response.status_code}: "
        f"{message_in(detail)}"
    )


def refused(error: openai.APIStatusError) -> str:
    """One line for a gateway API call that failed, like `describe`. The SDK's own message repeats the status."""
    detail = error.body if error.body is not None else error.response.text
    return f"{error.request.method} {error.request.url.path} answered HTTP {error.status_code}: {message_in(detail)}"


def message_in(detail: object) -> str:
    """The message in an error body, on one line."""
    # LiteLLM nests its message as {"detail": {"error": …}} or {"error": {"message": …}}; Langfuse {"message": …}.
    while is_json_object(detail):
        field = next((f for f in ("error", "detail", "message") if f in detail), None)
        if field is None:
            break
        detail = detail[field]
    return " ".join(str(detail).split())[:200]


def unreachable(error: httpx.TransportError | openai.APIConnectionError) -> str:
    # openai's message is always "Connection error.": the httpx error it wraps says what failed.
    # A timeout's message can be empty.
    detail = str(error.__cause__ or error) or type(error).__name__
    return f"no answer from the platform ({detail}); `llm-bonsai status` shows whether a pod is down or restarting"


def main() -> None:
    for handled in EXIT_SIGNALS:
        signal.signal(handled, exit_on_signal)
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
    except openai.APIStatusError as error:
        report.error(refused(error))
        sys.exit(1)
    except openai.APIResponseValidationError as error:
        bug(error)
    except openai.APIError as error:  # e.g. an error event in a streamed reply
        report.error(f"the gateway's reply failed: {error.message}")
        sys.exit(1)
    except Exception as error:
        bug(error)


ISSUES = "https://github.com/cauabernardino/llm-bonsai/issues"


def bug(error: Exception) -> NoReturn:
    """What isn't an expected failure is a bug in llm-bonsai: the traceback says where, then how to report it."""
    sys.excepthook(type(error), error, error.__traceback__)
    report.error(
        f"that's a bug in llm-bonsai. `llm-bonsai debug bundle llm-bonsai-debug.tgz` gathers the platform's state "
        f"and logs for an issue: {ISSUES}"
    )
    sys.exit(1)
