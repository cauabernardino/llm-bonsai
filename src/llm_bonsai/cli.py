"""The `llm-bonsai` command.

`setup` builds the lab, `status` shows its pods, `usage` its traffic, `probe` pokes it, `ui` opens it
in a browser, `config` shows how it's configured, `teardown` removes it.
"""

import json
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import FrameType
from typing import Annotated, TypeGuard

import httpx
import tomli_w
import typer
from rich.text import Text

from llm_bonsai import __version__, chat, lab_config, report, status, usage
from llm_bonsai.catalog import GATEWAY, LANGFUSE, MODELS_NAMESPACE, PROMETHEUS, SUPPORT_BOT
from llm_bonsai.clients.tunnels import PortForward, port_in_use
from llm_bonsai.config import LabLocation
from llm_bonsai.errors import LabError
from llm_bonsai.lab import Lab
from llm_bonsai.lab_config import Access
from llm_bonsai.models import Service
from llm_bonsai.probe.cli import app as probe_app
from llm_bonsai.setup import infra
from llm_bonsai.setup.cli import app as setup_app
from llm_bonsai.setup.infra import LANGFUSE as LANGFUSE_CHART

app = typer.Typer(
    help="A real GenAI platform, deliberately kept tiny: LiteLLM, Ollama, Langfuse and Prometheus on Kubernetes.",
    no_args_is_help=True,
    # Locals in tracebacks would print API keys and passwords.
    pretty_exceptions_show_locals=False,
)
app.add_typer(setup_app, name="setup")
app.add_typer(probe_app, name="probe")


class ShowFormat(StrEnum):
    table = "table"
    toml = "toml"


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
def ui(ctx: typer.Context) -> None:
    """Open Langfuse, the LiteLLM UI and, if installed, Prometheus in the browser, until Ctrl-C.

    They are served on the domain and ports in the lab config (default localhost:3000, :4000 and :9090).
    """
    lab = Lab.of(ctx)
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


config_app = typer.Typer(
    help="The lab config, bonsai.toml in the lab home: domain, ports and models.", no_args_is_help=True
)
app.add_typer(config_app, name="config")


@config_app.command("init")
def config_init(ctx: typer.Context) -> None:
    """Write a commented bonsai.toml with every default, to edit. Never overwrites one."""
    path = Lab.of(ctx).location.home / lab_config.FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(lab_config.STARTER)
    report.line(("wrote ", "bold green"), str(path), " — edit it, then `llm-bonsai config show`")


def ollama_tags(ollama_list: str) -> set[str]:
    """The model tags in `ollama list` output: its first column, after the header."""
    return {line.split()[0] for line in ollama_list.splitlines()[1:] if line.strip()}


def same_model(tag: str) -> str:
    return tag if ":" in tag else f"{tag}:latest"  # `ollama list` always shows the tag


def undeclared_downloads(lab: Lab) -> list[str]:
    """Models Ollama keeps on disk that no model group uses any more; nothing if the lab can't be asked."""
    try:
        # A short timeout: `config show` is mostly about the file, and the cluster may be stopped.
        listed = lab.kube.kubectl(
            "--request-timeout=5s", "exec", "deploy/ollama", "--", "ollama", "list", namespace=MODELS_NAMESPACE
        )
    except LabError:
        return []
    declared = {same_model(group.ollama) for group in lab.config.models}
    return sorted(tag for tag in ollama_tags(listed) if same_model(tag) not in declared)


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    fmt: Annotated[
        ShowFormat,
        typer.Option(
            "--format",
            help="table: each setting, where it comes from and what applies it. "
            "toml: the effective config as a current-version file.",
        ),
    ] = ShowFormat.table,
) -> None:
    """Print the effective lab config: the file's values, and the defaults for what it leaves out."""
    lab = Lab.of(ctx)
    config = lab.config
    if fmt is ShowFormat.toml:
        # Not through rich, which would wrap long lines: this output is meant to be saved as a file.
        sys.stdout.write(tomli_w.dumps(lab_config.document(config)))
        return
    if config.path is None:
        source = (
            f"no {lab_config.FILE_NAME} in {lab.location.home}: built-in defaults (`llm-bonsai config init` writes one)"
        )
    else:
        source = str(config.path)
    report.line(("Lab config ", "bold"), source)
    table = report.table("setting", "value", "from", "applied by")
    for key, value, set_in_file in lab_config.settings(config):
        table.add_row(key, value, "file" if set_in_file else Text("default", style="dim"), lab_config.applied_by(key))
    report.show(table)
    undeclared = undeclared_downloads(lab)
    if undeclared:
        report.note(
            f"Ollama also has {', '.join(undeclared)} on disk, from model groups no longer declared. "
            "They stay until `llm-bonsai teardown`."
        )
    warning = lab_config.domain_warning(config.access.domain)
    if warning:
        report.line(("warning: ", "bold yellow"), warning)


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
