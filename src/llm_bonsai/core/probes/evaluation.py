"""Score the support assistant over a built-in eval suite, as one experiment run per prompt version.

The suite runs through the same runner as `llm-bonsai eval run`: every answer is scored by a keyword
check and, optionally, by the default chat model group acting as a judge. Run it once per prompt
version and compare the runs in Langfuse.
"""

import dataclasses
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import SUPPORT_BOT
from llm_bonsai.clients.lab import Lab
from llm_bonsai.core.assistant import Variant
from llm_bonsai.core.evals import run as runner
from llm_bonsai.core.evals.suite import VERSION, Case, Suite, SuiteFile

DATASET = "support-faq"  # also its name in Langfuse, as before eval suites, rather than eval-<suite>

# Each case passes the keyword check if its answer mentions any of `must_mention`; `expected` is the judge's
# reference answer.
CASES = [
    Case(id=id_, input=question, expected=answer, must_mention=must_mention)
    for id_, question, answer, must_mention in [
        ("refund-window", "How long do I have to ask for a refund?", "Within 30 days of purchase.", ("30 days",)),
        ("refund-time", "When will my refund arrive?", "In 5 to 10 business days.", ("5 to 10", "5-10")),
        ("express", "How fast is express delivery?", "1 day.", ("1 day", "one day", "next day")),
        ("paypal", "Can I pay with PayPal?", "Yes, PayPal is accepted.", ("yes",)),
        ("chargeback", "How soon do you answer a chargeback?", "With evidence within 7 days.", ("7 days",)),
        ("currencies", "Which currencies can my card be charged in?", "EUR, USD or GBP.", ("usd", "gbp")),
        ("cancel", "Can I cancel my order?", "Yes, free of charge until it ships.", ("until it ship",)),
        ("support-hours", "When is support available?", "9:00 to 17:00 CET, Monday to Friday.", ("9:00", "17:00")),
    ]
]  # fmt: skip


def suite(variant: Variant) -> SuiteFile:
    """The built-in suite, answered by the assistant with this prompt version."""
    built_in = Suite.model_validate(
        {
            "version": VERSION,
            "description": "Support FAQ questions with the facts an answer must mention.",
            "scorers": ["keyword", "judge"],
            "target": {"assistant": variant.value},
            "cases": [case.model_dump(exclude_none=True) for case in CASES],
        }
    )
    return SuiteFile(DATASET, Path(__file__), built_in, langfuse_name=DATASET)


@dataclass(frozen=True)
class Row:
    question: str
    answer: str
    keyword: bool
    rating: int | None
    judge_reply: str | None  # None when the judge was off


def row(result: runner.CaseResult) -> Row:
    rating = result.scores.get("judge")
    return Row(
        question=result.input,
        answer=result.answer,
        keyword=result.scores.get("keyword") == 1.0,
        rating=None if rating is None else int(rating),
        judge_reply=result.judge_reply,
    )


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def one_line(text: str) -> str:
    return " ".join(text.split())


def takeaways(rows: list[Row], total: int, judge: str | None) -> list[str]:
    """`judge` is the model group that judged, or None when the judge was off."""
    bullets: list[str] = []
    if len(rows) < total:
        bullets.append(f"{total - len(rows)} of {total} items failed (error or timeout) and have no scores.")
    hits = sum(r.keyword for r in rows)
    bullets.append(
        f"Keyword check: {hits} of {len(rows)} answers mention the expected fact. It is deterministic, so the "
        "same answer always gets the same score, but it only knows the words it was given."
    )
    if not judge:
        return bullets
    rated = [(r, r.rating) for r in rows if r.rating is not None]
    unparsed = len(rows) - len(rated)
    if not rated:
        bullets.append(f"Judge: none of the {unparsed} replies was a single number 1–5, so there is no judge score.")
        return bullets
    mean = sum(rating for _, rating in rated) / len(rated)
    failures = ""
    if unparsed:
        failures = f", and {plural(unparsed, 'parse failure')} (replies that weren't a single number 1–5)"
    bullets.append(f"Judge ({judge} rating 1–5): mean {mean:.1f} over {plural(len(rated), 'answer')}{failures}.")

    calibration = (
        "A small judge is unreliable: before trusting any LLM judge, score a sample by hand and check the judge "
        "against those human labels (calibration)."
    )
    ratings = {rating for _, rating in rated}
    contradictions = sum(1 for r, rating in rated if (r.keyword and rating <= 2) or (not r.keyword and rating >= 4))
    if len(rated) > 1 and len(ratings) == 1 and contradictions:
        verdict = (
            f"The judge gave all {len(rated)} answers it rated a {rated[0][1]}, including {contradictions} the "
            "keyword check contradicts: it isn't judging the answer at all."
        )
    elif len(rated) > 1 and len(ratings) == 1:
        verdict = (
            f"The judge gave all {len(rated)} answers it rated a {rated[0][1]}, and the keyword check agrees with "
            "each, so this run can't tell a correct judge from one that always says the same number."
        )
    elif contradictions:
        verdict = (
            f"The judge contradicted the keyword check on {plural(contradictions, 'answer')} (a high rating for an "
            "answer missing the fact, or the reverse)."
        )
    else:
        verdict = f"Judge and keyword check agreed on every rated answer, but {len(rows)} items prove little."
    bullets.append(f"{verdict} {calibration}")
    return bullets


def run(lab: Lab, variant: Variant, judge: bool) -> None:
    plan = runner.plan(lab.config, suite(variant), SUPPORT_BOT)
    if not judge:
        plan = dataclasses.replace(plan, judge_model=None)
    other = other_variant(variant)
    # The comparison is with the other prompt version, which each run records in its metadata.
    prepared = runner.prepare(lab, plan, compare_with={"assistant": other.value})
    report.header(
        f"{SUPPORT_BOT} (long-lived key from `llm-bonsai setup teams`), for the app"
        + (" and the judge" if judge else ""),
        f"the {len(prepared.dataset.items)} questions of dataset {DATASET}, with the {prepared.target}",
    )
    for change in runner.describe_changes(prepared.changes):
        report.line(("Langfuse ", "bold"), change)
    result = runner.run(prepared, lambda case: report.note(f"  · {case.input}"))

    rows = [row(case_result) for case_result in result.results]
    scored = report.table(
        report.right("#"),
        report.fixed("keyword"),
        report.right("judge"),
        report.prose("question"),
        report.prose("answer", share=2),
        lines=True,
    )
    for n, r in enumerate(rows, start=1):
        rating = str(r.rating) if r.rating is not None else ("?" if judge else "–")
        keyword = Text("pass", style="green") if r.keyword else Text("miss", style="red")
        scored.add_row(str(n), keyword, rating, one_line(r.question), one_line(r.answer))
    report.show(scored)
    unparsed = Counter(r.judge_reply for r in rows if judge and r.rating is None)
    if unparsed:
        replies = ", ".join(f"{reply!r} ×{n}" if n > 1 else repr(reply) for reply, n in unparsed.most_common())
        report.line(("Judge replies that didn't parse (shown as ?): ", "yellow"), replies)
    report.console.print()
    report.line(
        ("Run ", "bold"),
        repr(result.run_name),
        (" (`llm-bonsai ui` first): ", "dim"),
        lab.langfuse.experiments_url(result.experiment_id),
    )
    if result.previous_id:
        report.line(
            (f"Side by side with the latest {other} run: ", "bold"),
            lab.langfuse.experiments_url(result.previous_id, result.experiment_id),
        )

    report.summary(
        *takeaways(rows, result.cases, plan.judge_model),
        not_shown=None
        if result.previous_id
        else f"the comparison. Run `llm-bonsai probe eval --prompt {other}` to get a run of the "
        "other prompt version, and a link that shows both side by side.",
    )


def other_variant(variant: Variant) -> Variant:
    return Variant.strict if variant is Variant.baseline else Variant.baseline
