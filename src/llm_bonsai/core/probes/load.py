"""Closed-loop load test against the gateway: N workers, each streaming one request
after another for a fixed duration.

Reports latency, TTFT (time to the first chunk with non-empty delta.content) and the
error rate per concurrency level. Run a sweep to watch requests queue once concurrency
passes what the model server runs in parallel (OLLAMA_NUM_PARALLEL=2 here).
"""

import asyncio
import json
import statistics
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from llm_bonsai import report
from llm_bonsai.catalog import SUPPORT_BOT, key_var
from llm_bonsai.clients.lab import Lab

PROMPT = "Explain in three sentences why the sky is blue."
# A failing request returns instantly; pause so a dead gateway doesn't become a hot loop.
ERROR_BACKOFF_S = 0.25


@dataclass(frozen=True)
class Attempt:
    """One request sent by the load generator."""

    started: float  # seconds since the run began
    latency: float
    ttft: float | None
    error: str | None


class LoadGenerator:
    """Closed-loop streaming traffic to one model with one key."""

    def __init__(self, base_url: str, key: str, model: str, max_tokens: int = 64) -> None:
        self.base_url = base_url
        self.model = model
        self.max_tokens = max_tokens
        self._key = key

    async def run(self, concurrency: int, duration: float) -> list[Attempt]:
        """Run `concurrency` workers for `duration` seconds and return every attempt."""
        attempts: list[Attempt] = []
        t0 = time.perf_counter()

        async def worker(client: httpx.AsyncClient) -> None:
            while (begin := time.perf_counter()) - t0 < duration:
                try:
                    ttft, error = await self._one_request(client)
                except httpx.HTTPError as exc:
                    ttft, error = None, type(exc).__name__
                attempts.append(
                    Attempt(started=begin - t0, latency=time.perf_counter() - begin, ttft=ttft, error=error)
                )
                if error:
                    await asyncio.sleep(ERROR_BACKOFF_S)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self._key}"},
            timeout=httpx.Timeout(120, connect=5),
        ) as client:
            await asyncio.gather(*(worker(client) for _ in range(concurrency)))
        return attempts

    async def _one_request(self, client: httpx.AsyncClient) -> tuple[float | None, str | None]:
        """Stream one completion; returns (ttft, error)."""
        body = {
            "model": self.model,
            "stream": True,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": PROMPT}],
        }
        start = time.perf_counter()
        ttft = None
        async with client.stream("POST", "/v1/chat/completions", json=body) as response:
            if response.status_code != 200:
                await response.aread()
                return None, f"HTTP {response.status_code}"
            async for line in response.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                event: dict[str, Any] = json.loads(line.removeprefix("data: "))
                choices: list[dict[str, Any]] = event.get("choices") or [{}]
                if ttft is None and choices[0].get("delta", {}).get("content"):
                    ttft = time.perf_counter() - start
        return ttft, None


def support_bot_load(lab: Lab, model: str, max_tokens: int = 64) -> LoadGenerator:
    return LoadGenerator(lab.gateway.base_url, lab.credentials.get(key_var(SUPPORT_BOT)), model, max_tokens)


def percentile(values: Sequence[float], pct: int) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[pct - 1]


@dataclass(frozen=True)
class Level:
    """One concurrency level's measurements."""

    concurrency: int
    attempts: int
    ok: int
    rps: float
    p50: float | None
    p95: float | None
    ttft50: float | None
    ttft95: float | None
    errors: Counter[str]


def measure(concurrency: int, results: list[Attempt]) -> Level:
    ok = [r for r in results if r.error is None]
    # Requests in flight at the deadline still finish, so the run lasts longer than
    # --duration; divide by the real wall time or high concurrency looks faster than it is.
    wall = max((r.started + r.latency for r in results), default=1.0)
    latencies = [r.latency for r in ok]
    ttfts = [r.ttft for r in ok if r.ttft is not None]
    return Level(
        concurrency=concurrency,
        attempts=len(results),
        ok=len(ok),
        rps=len(ok) / wall,
        p50=percentile(latencies, 50),
        p95=percentile(latencies, 95),
        ttft50=percentile(ttfts, 50),
        ttft95=percentile(ttfts, 95),
        errors=Counter(r.error for r in results if r.error),
    )


def seconds(value: float | None) -> str:
    return f"{value:.2f}s" if value is not None else "–"


COLUMNS = ["conc", "reqs", "req/s", "p50 lat", "p95 lat", "p50 ttft", "p95 ttft"]


def row(level: Level) -> list[str]:
    """The level's cells, in COLUMNS order, then the errors."""
    errors = "0"
    if level.errors:
        kinds = ", ".join(f"{kind} ×{count}" for kind, count in level.errors.most_common())
        errors = f"{level.errors.total()} ({kinds})"
    return [
        str(level.concurrency), str(level.attempts), f"{level.rps:.2f}", seconds(level.p50), seconds(level.p95),
        seconds(level.ttft50), seconds(level.ttft95), errors,
    ]  # fmt: skip


LEGEND = "lat = time to the full answer, ttft = time to first token; p50 = median, p95 = 95th percentile"


def takeaways(levels: list[Level], ollama: bool) -> list[str]:
    """What the sweep showed. Assumes every level has successful requests, so its percentiles are set.

    `ollama` says whether the model group is served by the platform's Ollama, whose parallelism is known.
    """
    server = "Ollama" if ollama else "the model server"
    by_concurrency = {level.concurrency: level for level in levels}
    bullets: list[str] = []
    if ollama and 1 in by_concurrency and 2 in by_concurrency:
        one, two = by_concurrency[1], by_concurrency[2]
        assert one.ttft50 is not None and two.ttft50 is not None and one.p50 is not None and two.p50 is not None
        if two.ttft50 <= max(2 * one.ttft50, 0.5):
            ttft = (
                f"At 2 concurrent requests TTFT stayed low ({one.ttft50:.2f}s → {two.ttft50:.2f}s): Ollama works "
                "on 2 requests at once (OLLAMA_NUM_PARALLEL=2), so the second one doesn't wait."
            )
        else:
            ttft = f"At 2 concurrent requests TTFT already rose ({one.ttft50:.2f}s → {two.ttft50:.2f}s)."
        scaling = (
            f"throughput rose only {one.rps:.2f} → {two.rps:.2f} req/s, not 2×"
            if two.rps < 1.8 * one.rps
            else f"throughput went {one.rps:.2f} → {two.rps:.2f} req/s"
        )
        pace = "got slower" if two.p50 > 1.1 * one.p50 else "took about as long"
        bullets.append(f"{ttft} Each request {pace} (p50 {one.p50:.1f}s → {two.p50:.1f}s) and {scaling}.")
    base = by_concurrency.get(2, levels[0])
    top = levels[-1]
    if top.concurrency > base.concurrency:
        assert base.p50 is not None and top.p50 is not None and base.ttft50 is not None and top.ttft50 is not None
        rates = [level.rps for level in levels if level.concurrency >= base.concurrency]
        latency = f"p50 latency went {base.p50:.1f}s → {top.p50:.1f}s and TTFT {base.ttft50:.1f}s → {top.ttft50:.1f}s"
        if max(rates) <= 1.2 * base.rps and top.p50 > base.p50:
            bullets.append(
                f"From {base.concurrency} to {top.concurrency} concurrent requests, throughput stopped growing "
                f"({min(rates):.2f}–{max(rates):.2f} req/s) while {latency}: the extra time is spent waiting in "
                f"{server}'s queue, not computing. TTFT is what a chat user feels, and a queued request hasn't "
                "started generating at all."
            )
        else:
            bullets.append(
                f"From {base.concurrency} to {top.concurrency} concurrent requests, throughput went "
                f"{base.rps:.2f} → {top.rps:.2f} req/s while {latency}."
            )
    return bullets


def run(lab: Lab, levels: list[int], duration: float, model: str | None, max_tokens: int) -> None:
    lab.gateway.require()
    model = model or lab.config.default_chat
    generator = support_bot_load(lab, model, max_tokens)
    report.header(
        f"{SUPPORT_BOT} (long-lived key from `llm-bonsai setup teams`)",
        f"{PROMPT!r} (every request, streamed, max_tokens={max_tokens})",
    )
    results_table = report.table(
        *map(report.right, COLUMNS), "errors", title=f"{model}, {duration:.0f}s per concurrency level", caption=LEGEND
    )
    measured: list[Level] = []
    with report.live(results_table):
        for concurrency in levels:
            results = asyncio.run(generator.run(concurrency, duration))
            measured.append(measure(concurrency, results))
            results_table.add_row(*row(measured[-1]))

    if any(level.ok == 0 for level in measured):
        report.line(
            ("Some levels had no successful requests; see the errors column ", "yellow"),
            "(HTTP 401/403: the key can't use this model; ConnectError: the gateway went away).",
        )
        return
    if any(level.ok < 20 for level in measured):
        report.note("p95 over fewer than 20 requests is close to the slowest one; use --duration for more.")
    report.summary(
        *takeaways(measured, ollama=model in {group.name for group in lab.config.models if group.local}),
        not_shown="how CPU-based autoscaling misreads this. Once the server is saturated, its CPU looks "
        "the same at 2 or 8 requests, which is why serving stacks scale on queue depth instead "
        "(e.g. vLLM's num_requests_waiting). Also, this is closed-loop load (each worker waits for "
        "its answer), gentler than real open traffic.",
    )
