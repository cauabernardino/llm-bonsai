"""`llm-bonsai setup`: the build commands of 0.3, kept for 0.4 as hidden aliases. Each names the command that replaced
it, then runs that. They go in 0.5."""

from typing import Annotated

import typer

from llm_bonsai import report
from llm_bonsai.commands import apply, host
from llm_bonsai.commands import credentials as credentials_command
from llm_bonsai.errors import LabError

app = typer.Typer(
    rich_markup_mode="markdown",
    help="Replaced by `apply` and `host`; gone in 0.5.",
    no_args_is_help=True,
)
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Apply this machine's lab config without asking.")]


def moved(old: str, new: str) -> None:
    report.warning(f"`llm-bonsai setup {old}` is now `llm-bonsai {new}`; running that")


@app.command("preflight")
def preflight(ctx: typer.Context) -> None:
    """Now `host check`."""
    moved("preflight", "host check")
    host.check(ctx)


@app.command("cluster")
def cluster(ctx: typer.Context) -> None:
    """Now `host up`."""
    moved("cluster", "host up")
    host.up(ctx)


@app.command("all")
def all_steps(ctx: typer.Context, yes: Yes = False) -> None:
    """Now `apply --force`."""
    moved("all", "apply --force")
    apply.run(ctx, force=True, yes=yes)


@app.command("secrets")
def secrets(ctx: typer.Context, force: Annotated[bool, typer.Option("--force")] = False) -> None:
    """Now `apply --only secrets`, or `credentials generate --force`."""
    if force:
        moved("secrets --force", "credentials generate --force")
        credentials_command.generate(ctx, force=True)
        return
    moved("secrets", "apply --only secrets --force")
    apply.run(ctx, only=["secrets"], force=True)


@app.command("litellm")
def litellm(
    ctx: typer.Context,
    set_values: Annotated[list[str] | None, typer.Option("--set", metavar="KEY=VALUE")] = None,
    yes: Yes = False,
) -> None:
    """Now `apply --only litellm --force`."""
    sets = "".join(f" --set {value}" for value in set_values or [])
    moved("litellm", f"apply --only litellm --force{sets}")
    apply.run(ctx, only=["litellm"], force=True, set_values=set_values or (), yes=yes)


@app.command("teams")
def teams(ctx: typer.Context, prune: Annotated[bool, typer.Option("--prune")] = False, yes: Yes = False) -> None:
    """Now `apply --only teams --force`."""
    moved("teams", "apply --only teams --force" + (" --prune" if prune else ""))
    apply.run(ctx, only=["teams"], force=True, prune=prune, yes=yes)


@app.command("prometheus")
def prometheus(ctx: typer.Context) -> None:
    """Now `[prometheus] enabled = true` in the lab config, then `apply`."""
    raise LabError(
        "Prometheus is part of the lab config now: add `[prometheus]` with `enabled = true` to bonsai.toml, "
        "then run `llm-bonsai apply`"
    )


def step_alias(step: str) -> None:
    """`setup <step>` for a step with no options of its own: `apply --only <step> --force`."""

    def alias(ctx: typer.Context, yes: Yes = False) -> None:
        moved(step, f"apply --only {step} --force")
        apply.run(ctx, only=[step], force=True, yes=yes)

    alias.__doc__ = f"Now `apply --only {step} --force`."
    app.command(step)(alias)


for name in (
    "namespaces",
    "ollama",
    "postgres",
    "valkey",
    "cert-manager",
    "clickhouse-operator",
    "langfuse",
    "ingress",
):
    step_alias(name)
