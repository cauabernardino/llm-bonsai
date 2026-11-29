"""Hit a key's rate limit, then spend through its budget.

Runs on a throwaway key in the payments-ai team (3 requests/minute, and a budget of about one long
request: $0.05 at the default price), so it can be re-run without exhausting payments-ai's own key.
"""

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import openai

from llm_bonsai import report
from llm_bonsai.catalog import PAYMENTS_AI
from llm_bonsai.clients.lab import Lab
from llm_bonsai.config.lab_config import Price
from llm_bonsai.core.errors import LabError

RPM_LIMIT = 3
QUICK_REQUESTS = 10
QUICK_PROMPT = "hi"
LONG_PROMPT = "Summarise this refund policy in one sentence. " + (
    "Customers may return items within thirty days for a full refund. " * 30
)
LONG_PROMPT_TOKENS = 425  # about; enough to price a request before sending it
LONG_MAX_TOKENS = 20
DEFAULT_WINDOW_S = 60.0
MAX_BUDGET_REQUESTS = 9


@dataclass(frozen=True)
class RateLimitResult:
    allowed: int
    retry_after: str | None  # from the first 429, if any
    reset_in: float
    spent: float


@dataclass(frozen=True)
class Crossing:
    """The request that started under the budget and ended over it."""

    request: int
    before: float
    after: float


@dataclass(frozen=True)
class BudgetResult:
    crossing: Crossing | None
    refused_at: int
    status: int
    spent: float


def seconds_until_reset(message: str, now: datetime) -> float:
    """LiteLLM's 429 says when the window resets: 'Limit resets at: 2026-11-27 20:45:56 UTC'."""
    found = re.search(r"Limit resets at: ([\d-]+ [\d:]+) UTC", message)
    if not found:
        return DEFAULT_WINDOW_S
    reset_at = datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    return max(0.0, (reset_at - now).total_seconds()) + 1


def wait_for_window(seconds: float) -> None:
    with report.console.status(f"waiting {seconds:.0f}s for the rate-limit window to reset…"):
        time.sleep(seconds)
    report.note(f"waited {seconds:.0f}s for the rate-limit window to reset")


def rate_limit_part(client: openai.OpenAI, model: str) -> RateLimitResult:
    report.section(f"Part 1: rate limit, {QUICK_REQUESTS} requests in a row")
    allowed, retry_after, reset_in, spent = 0, None, DEFAULT_WINDOW_S, 0.0
    limited = False
    for n in range(1, QUICK_REQUESTS + 1):
        try:
            raw = client.chat.completions.with_raw_response.create(
                model=model, max_tokens=1, messages=[{"role": "user", "content": QUICK_PROMPT}]
            )
        except openai.RateLimitError as error:
            if not limited:
                limited = True
                retry_after = error.response.headers.get("retry-after")
                reset_in = seconds_until_reset(str(error), datetime.now(UTC))
                report.line(
                    f"  #{n:<2} ",
                    report.http(429),
                    (f"  retry-after: {retry_after}, window resets in {reset_in:.0f}s", "dim"),
                )
            else:
                report.line(f"  #{n:<2} ", report.http(429))
            continue
        allowed += 1
        spent += float(raw.headers["x-litellm-response-cost"])
        report.line(f"  #{n:<2} ", report.http(200))
    report.line((f"  → {allowed} of {QUICK_REQUESTS} allowed", "bold"))
    return RateLimitResult(allowed, retry_after, reset_in if limited else 0.0, spent)


def long_request_cost(price: Price) -> float:
    return LONG_PROMPT_TOKENS * price.input + LONG_MAX_TOKENS * price.output


def budget_for(price: Price) -> float:
    """About one long request's worth, rounded ($0.05 at the default price): whatever the model group's
    made-up price, the first or second long request crosses it."""
    return float(f"{long_request_cost(price):.1g}")


def budget_part(client: openai.OpenAI, model: str, spent: float, budget: float) -> BudgetResult:
    report.section(f"Part 2: budget, expensive requests until the gateway says no (budget ${budget:g})")
    report.note(f"  spend so far: ${spent:.4f} (part 1)")
    crossing = None
    for n in range(1, MAX_BUDGET_REQUESTS + 1):
        try:
            raw = client.chat.completions.with_raw_response.create(
                model=model, max_tokens=LONG_MAX_TOKENS, messages=[{"role": "user", "content": LONG_PROMPT}]
            )
        except openai.RateLimitError as error:
            wait_for_window(seconds_until_reset(str(error), datetime.now(UTC)))
            continue
        except openai.APIStatusError as error:
            if "Budget has been exceeded" not in str(error):
                raise
            report.line(f"  #{n}  ", report.http(error.status_code), "  Budget has been exceeded")
            return BudgetResult(crossing, n, error.status_code, spent)
        cost = float(raw.headers["x-litellm-response-cost"])
        crossed = spent < budget <= spent + cost
        if crossed:
            crossing = Crossing(n, spent, spent + cost)
        note = (f"  ← crossed ${budget:g}, still allowed", "yellow") if crossed else ""
        report.line(f"  #{n}  ", report.http(200), f"  ${spent:.4f} → ${spent + cost:.4f}", note)
        spent += cost
    raise LabError(f"the gateway never enforced the ${budget:g} budget in {MAX_BUDGET_REQUESTS} requests")


def takeaways(quick: RateLimitResult, budget: BudgetResult, recorded: float) -> list[str]:
    if quick.allowed < QUICK_REQUESTS:
        backoff = f" with retry-after: {quick.retry_after}" if quick.retry_after else ""
        rate = (
            f"Rate limit: {quick.allowed} of {QUICK_REQUESTS} requests got through; the rest got HTTP 429{backoff}, "
            "i.e. back off and try again later."
        )
    else:
        rate = (
            f"Rate limit: all {QUICK_REQUESTS} requests got through, so the {RPM_LIMIT}/minute limit wasn't enforced."
        )
    if budget.crossing:
        crossing = budget.crossing
        spend = (
            f"Budget: part 2 request #{crossing.request} started under budget (${crossing.before:.4f}) and ended "
            f"over it (${crossing.after:.4f}), and it was allowed; request #{budget.refused_at} was refused. "
            "Spend is checked before a request and charged after it, so you can overspend by up to one "
            "request's cost: cap max_tokens or leave headroom. (Shown for requests one at a time; concurrent "
            "requests weren't tested.)"
        )
    else:
        spend = f"Budget: part 2 request #{budget.refused_at} was refused."
    bullets = [
        rate,
        spend,
        f"The budget refusal is HTTP {budget.status} 'Budget has been exceeded', not 429: retrying won't help "
        "until someone raises the budget.",
    ]
    if recorded < budget.spent - 1e-6:
        bullets.append(
            f"Postgres still showed ${recorded:.4f} of ${budget.spent:.4f}: spend is written in batches, so the "
            "gateway enforced the budget from its own counters, not from Postgres."
        )
    return bullets


def run(lab: Lab) -> None:
    group = lab.config.first("chat")
    if group.price is None or long_request_cost(group.price) == 0:
        raise LabError(
            f"probe limits needs a price on the default chat model group, {group.name}: without one no "
            "request costs anything, so no budget can run out. Add `price` to it in the lab config."
        )
    model, budget = group.name, budget_for(group.price)
    lab.gateway.require()
    report.header(
        f"throwaway key, team {PAYMENTS_AI}: {RPM_LIMIT} requests/min, ${budget:g} budget (deleted at the end)",
        f"part 1 {QUICK_PROMPT!r} (max_tokens=1) · part 2 a {len(LONG_PROMPT)}-char refund policy "
        f"(max_tokens={LONG_MAX_TOKENS}, ~${long_request_cost(group.price):.2g} each): {LONG_PROMPT[:90]}…",
    )
    with lab.gateway.temporary_key(
        "probe-limits", team=PAYMENTS_AI, models=[model], rpm_limit=RPM_LIMIT, max_budget=budget
    ) as key:
        client = lab.gateway.client(key)
        quick = rate_limit_part(client, model)
        if quick.reset_in:
            wait_for_window(quick.reset_in)
        budget_result = budget_part(client, model, quick.spent, budget)
        with lab.gateway.admin() as admin:
            recorded = admin.key_spend(key)

    spend = report.table("spend, according to", report.right("$"))
    spend.add_row("x-litellm-response-cost headers, summed", f"{budget_result.spent:.4f}")
    spend.add_row("Postgres (/v2/key/info), right now", f"{recorded:.4f}")
    report.show(spend)
    report.summary(*takeaways(quick, budget_result, recorded))
