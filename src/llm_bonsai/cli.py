"""The `llm-bonsai` command.

`setup` builds the lab, `status` shows its pods, `usage` its traffic, `probe` pokes it, `ui` opens it
in a browser, `config` shows how it's configured, `teardown` removes it.
"""

import signal
import sys
from datetime import datetime
from types import FrameType
from typing import Annotated, TypeGuard

import httpx
import typer

from llm_bonsai import __version__, report
from llm_bonsai.catalog import SUPPORT_BOT
from llm_bonsai.commands import chat, status, ui, usage
from llm_bonsai.commands import config as config_command
from llm_bonsai.commands.probe.cli import app as probe_app
from llm_bonsai.commands.setup import infra
from llm_bonsai.commands.setup.cli import app as setup_app
from llm_bonsai.config.location import LabLocation
from llm_bonsai.errors import LabError
from llm_bonsai.lab import Lab

app = typer.Typer(
    help="A real GenAI platform, deliberately kept tiny: LiteLLM, Ollama, Langfuse and Prometheus on Kubernetes.",
    no_args_is_help=True,
    # Locals in tracebacks would print API keys and passwords.
    pretty_exceptions_show_locals=False,
)
app.add_typer(setup_app, name="setup")
app.add_typer(probe_app, name="probe")


@app.command("status")
def status_command(ctx: typer.Context) -> None:
    """Show the node and each piece of the lab: pods ready, restarts, memory used. Read-only, kubectl only.

    Exits with 1 when the node or a required piece isn't ready. Whether the gateway answers requests is
    `probe smoke`'s job.
    """
    if not status.run(Lab.of(ctx).kube):
        raise typer.Exit(code=1)


@app.command("usage")
def usage_command(
    ctx: typer.Context,
    by: Annotated[
        usage.By,
        typer.Option(help="member: each team with its keys. end-user: the request's `user`. model: model groups."),
    ] = usage.By.member,
    team: Annotated[
        str | None,
        typer.Option(
            help="Only this team (its alias; teams that still exist). With --by end-user: the end users of the "
            "keys now in that team."
        ),
    ] = None,
    days: Annotated[int | None, typer.Option(help="The last N UTC days, today included (default 7).")] = None,
    since: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"], help="First UTC day.")] = None,
    until: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"], help="Last UTC day (default today).")] = None,
    include_probe: Annotated[
        bool,
        typer.Option(
            "--include-probe",
            help="Also count the probes' traffic: the probe teams' keys (which `chat` uses without --as) "
            "and the master key.",
        ),
    ] = False,
    include_deleted: Annotated[
        bool,
        typer.Option("--include-deleted", help="Also count deleted teams and keys, whose history the gateway keeps."),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the rows as JSON instead of a table.")] = False,
) -> None:
    """Requests, tokens and spend from the gateway, by team and member, end user or model group.

    Without the --include flags, the probes' traffic and deleted teams and keys are left out, and a note says
    how much. End users are listed under the teams of the keys they used, as those teams are named now.
    """
    lab = Lab.of(ctx)
    configured = {team.alias for team in lab.config.teams}
    start, end = usage.window(days, since.date() if since else None, until.date() if until else None, usage.today_utc())
    with lab.gateway.admin() as admin:
        usage.run(
            admin,
            configured=configured,
            by=by,
            team=team,
            start=start,
            end=end,
            include_probe=include_probe,
            include_deleted=include_deleted,
            as_json_output=as_json,
        )


@app.command("ui")
def ui_command(ctx: typer.Context) -> None:
    """Open Langfuse, the LiteLLM UI and, if installed, Prometheus in the browser, until Ctrl-C.

    They are served on the domain and ports in the lab config (default localhost:3000, :4000 and :9090).
    """
    ui.run(Lab.of(ctx))


config_app = typer.Typer(
    help="The lab config, bonsai.toml in the lab home: domain, ports and models.", no_args_is_help=True
)
app.add_typer(config_app, name="config")


@config_app.command("init")
def config_init(ctx: typer.Context) -> None:
    """Write a commented bonsai.toml with every default, to edit. Never overwrites one."""
    config_command.init(Lab.of(ctx))


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    fmt: Annotated[
        config_command.ShowFormat,
        typer.Option(
            "--format",
            help="table: each setting, where it comes from and what applies it. "
            "toml: the effective config as a current-version file.",
        ),
    ] = config_command.ShowFormat.table,
) -> None:
    """Print the effective lab config: the file's values, and the defaults for what it leaves out."""
    config_command.show(Lab.of(ctx), fmt)


@app.command("chat")
def chat_command(
    ctx: typer.Context,
    model: Annotated[
        str | None,
        typer.Option(help="Gateway model group to talk to (default: the first chat model group the key may use)."),
    ] = None,
    system: Annotated[str | None, typer.Option(help="A system prompt for the whole conversation.")] = None,
    as_: Annotated[
        str,
        typer.Option(
            "--as",
            metavar="TEAM[/MEMBER]",
            help="Whose key to chat with: a team, or one of its members from the lab config.",
        ),
    ] = SUPPORT_BOT,
) -> None:
    """Chat with a model through the gateway, streamed; the conversation is one Langfuse session."""
    chat.run(Lab.of(ctx), model, system, as_)


@app.command("teardown")
def teardown(
    ctx: typer.Context,
    cluster: Annotated[
        bool, typer.Option("--cluster", help="Delete the lab's whole minikube profile instead.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
) -> None:
    """Uninstall the lab and all its data (model downloads, traces), keeping the cluster and its operators."""
    profile = Lab.of(ctx).location.minikube_profile
    if not yes:
        what = f"the whole minikube profile {profile!r}" if cluster else "the lab's releases and all their data"
        typer.confirm(f"Delete {what}?", abort=True)
    if cluster:
        infra.delete_cluster(profile)
    else:
        Lab.of(ctx).installer.uninstall()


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
