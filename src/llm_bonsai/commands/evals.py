"""`llm-bonsai eval`: write, list and run eval suites, the user's own datasets scored as Langfuse experiments."""

from typing import Annotated

import typer
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.commands.context import lab_of
from llm_bonsai.core.evals import run as runner
from llm_bonsai.core.evals import suite as suites
from llm_bonsai.core.evals.scorers import SCORERS
from llm_bonsai.core.evals.suite import Case, Suite
from llm_bonsai.core.teams import default_as

app = typer.Typer(
    rich_markup_mode="markdown",
    help="Eval suites: your own cases, a target and scorers, run as Langfuse experiments you can compare.",
    no_args_is_help=True,
)

SuiteName = Annotated[
    str, typer.Argument(metavar="SUITE", help="The suite's name: `evals/SUITE.toml` in the lab home.")
]


@app.command("init")
def init(ctx: typer.Context, name: SuiteName) -> None:
    """Write a commented starter suite to edit. Never overwrites one."""
    path = suites.write_starter(lab_of(ctx).location.home, name)
    report.line(("wrote ", "bold green"), str(path), f" — edit it, then `llm-bonsai eval run {name}`")


def describe_target(suite: Suite) -> str:
    if suite.target.assistant is not None:
        return f"assistant ({suite.target.assistant})"
    return f"prompt on {suite.target.model or 'the default chat model'}"


@app.command("list")
def list_suites(ctx: typer.Context) -> None:
    """The suites in the lab home, with their target, cases and scorers; a broken file shows what's wrong."""
    home = lab_of(ctx).location.home
    found = suites.every(home)
    if not found:
        report.note(f"No suites in {suites.folder(home)}; `llm-bonsai eval init <suite>` writes one.")
        return
    table = report.table(
        report.fixed("suite"),
        report.prose("target"),
        report.right("cases"),
        report.prose("scorers"),
        report.prose("description", share=2),
        title=str(suites.folder(home)),
    )
    for path, read in found:
        if isinstance(read, suites.SuiteFile):
            s = read.suite
            table.add_row(read.name, describe_target(s), str(len(s.cases)), ", ".join(s.scorers), s.description)
        else:
            problem = str(read).removeprefix(f"{path}: ")
            table.add_row(path.stem, Text("can't be read", style="bold red"), "–", "", Text(problem, style="red"))
    report.show(table)


@app.command("scorers")
def list_scorers() -> None:
    """The scorers a suite can list, the case field each reads, and what it checks."""
    table = report.table(report.fixed("scorer"), report.fixed("reads"), report.prose("checks", share=3))
    for scorer in SCORERS:
        table.add_row(Text(scorer.name, style="bold"), scorer.field or "expected, if set", scorer.passes)
    report.show(table)
    report.note("Each scorer grades only the cases that set the field it reads; the judge grades them all.")


def score_cell(result: runner.CaseResult, scorer: str) -> Text:
    if scorer == "judge":
        rating = result.scores.get("judge")
        return Text("?" if rating is None else f"{rating:g}", style="yellow" if rating is None else "")
    if scorer not in result.scores:
        return Text("–", style="dim")  # the case doesn't set the field this scorer reads
    return Text("pass", style="green") if result.scores[scorer] == 1.0 else Text("miss", style="red")


@app.command("run")
def run(
    ctx: typer.Context,
    name: SuiteName,
    as_: Annotated[
        str | None,
        typer.Option(
            "--as",
            metavar="TEAM[/MEMBER]",
            help="Whose key answers and judges: a team or one of its members (default: the lab config's first member).",
        ),
    ] = None,
) -> None:
    """Run a suite as one Langfuse experiment, scored by its scorers, and link a comparison with its last run.

    Exits with 1 when a case fails to run. Edit the suite and run it again to iterate: a changed prompt
    becomes a new prompt version, and changed cases update the dataset.
    """
    lab = lab_of(ctx)
    as_ = as_ or default_as(lab.config)
    planned = runner.plan(lab.config, suites.load(lab.location.home, name), as_)
    s = planned.suite.suite
    report.pairs(
        ("Suite", f"{planned.suite.path} ({len(s.cases)} cases)"),
        ("Key", f"{as_}, for the target{' and the judge' if planned.judge_model else ''}"),
        ("Scorers", ", ".join(s.scorers) + (f" (judge: {planned.judge_model})" if planned.judge_model else "")),
        label_style="bold cyan",
    )
    for warning in planned.warnings:
        report.line(("warning: ", "bold yellow"), warning)

    def on_case(case: Case) -> None:
        report.note(f"  · {case.id}: {' '.join(case.input.split())}")

    prepared = runner.prepare(lab, planned)
    report.line(("Target ", "bold"), prepared.target)
    for change in runner.describe_changes(prepared.changes):
        report.line(("Langfuse ", "bold"), change)
    result = runner.run(prepared, on_case)
    table = report.table(
        report.fixed("case"),
        *(report.fixed(scorer) for scorer in s.scorers),
        report.prose("answer", share=2),
        lines=True,
    )
    for case in result.results:
        table.add_row(case.id, *(score_cell(case, scorer) for scorer in s.scorers), " ".join(case.answer.split()))
    report.show(table)
    for line in runner.summary(result, s.scorers, planned.judge_model):
        report.line(("• ", "bold"), line)
    report.console.print()
    report.line(
        ("Run ", "bold"), ("(`llm-bonsai ui` first): ", "dim"), lab.langfuse.experiments_url(result.experiment_id)
    )
    if result.previous_id:
        report.line(
            ("Side by side with the previous run: ", "bold"),
            lab.langfuse.experiments_url(result.previous_id, result.experiment_id),
        )
    else:
        report.note(
            "The suite's first run: edit it and run it again, and the next run links a comparison with this one."
        )
    if len(result.results) < result.cases:
        raise typer.Exit(code=1)
