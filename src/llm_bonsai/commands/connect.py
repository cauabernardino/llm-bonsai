"""`llm-bonsai connect`: what a tool needs to use the gateway, as `export` lines for `eval`."""

import shlex
import sys
from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.catalog import Tool, tool_key_alias, tool_key_var
from llm_bonsai.commands.context import lab_of, on_lab_host
from llm_bonsai.core import connect
from llm_bonsai.core.teams import default_as, key_holder, planned


def command(
    ctx: typer.Context,
    tool: Annotated[
        Tool,
        typer.Argument(
            help="claude-code (Claude Code), anthropic (any tool on Anthropic's API), "
            "openai (any OpenAI-compatible tool), or env (both APIs, for scripts).",
            show_default=False,
        ),
    ],
    as_: Annotated[
        str | None,
        typer.Option(
            "--as",
            metavar="TEAM[/MEMBER]",
            help="Whose limits the tool's key gets: a team, or one of its members (default: the lab config's first "
            "member).",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(help="The model group the tool uses (default: the first chat model group the key may use)."),
    ] = None,
    revoke: Annotated[bool, typer.Option("--revoke", help="Delete the tool's key instead.")] = False,
) -> None:
    """Print what a tool needs to use the gateway: its URL, a key of the tool's own and a model group.

    Run it as `eval "$(llm-bonsai connect claude-code)"`, then start the tool from that shell. The key is made on
    the first run, in the holder's team and with its limits, and `usage` shows it as "<holder> via <tool>".
    """
    lab = lab_of(ctx)
    as_ = as_ or default_as(lab.config)
    if revoke:  # by name alone: a holder taken out of the lab config may still have a key to revoke
        with lab.gateway.admin() as admin:
            held = connect.revoke(admin, lab.credentials, as_, tool)
        alias = tool_key_alias(as_, tool)
        done = (
            f"deleted {as_}'s key for {tool} ({alias})"
            if held
            else f"no key for {tool} saved for {as_}; deleted any key aliased {alias}"
        )
        report.progress(f"{done}{on_lab_host(lab)}")
        return
    holder = key_holder(planned(lab.config), as_)
    chosen = connect.model_for(holder, as_, model, lab.config)
    with lab.gateway.admin() as admin:
        key, new = connect.ensure_tool_key(admin, lab.credentials, holder, as_, tool)
    access = lab.access
    trust = connect.save_trust(lab.kube, lab.location.home) if access.network else None
    connection = connect.Connection(
        tool, access.url("gateway"), key, chosen, connect.is_local(chosen, lab.config), trust
    )
    sys.stdout.write(connection.exports())

    if new:
        where = on_lab_host(lab)
        report.progress(f"a new key for {tool}, {tool_key_alias(as_, tool)}, saved as {tool_key_var(as_, tool)}{where}")
    report.progress(f"{tool} uses {chosen} through the gateway as {as_}; `usage` shows it as {as_} via {tool}")
    warning = connect.agent_warning(tool, chosen, holder, lab.config)
    if warning:
        report.warning(warning)
    if not access.network:
        report.progress(f"{connection.gateway_url} answers only while `llm-bonsai ui` runs on this machine")
    if sys.stdout.isatty():
        options = "".join(
            f" {name} {shlex.quote(value)}" for name, value in (("--as", as_), ("--model", model)) if value
        )
        report.progress(f'To set them in your shell: eval "$(llm-bonsai connect {tool}{options})"')
