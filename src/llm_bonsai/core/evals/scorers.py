"""Scorers: the ways an answer is graded against a case's expectation.

All but the judge are deterministic: the same answer always gets the same score. The judge asks a
model group for a rating from 1 to 5, and a reply that isn't one is counted, never scored.
"""

import re
from dataclasses import dataclass

import openai
from langfuse import Evaluation


@dataclass(frozen=True)
class Scorer:
    name: str
    field: str | None  # the case field it reads; None for the judge, which reads `expected` when it can
    passes: str  # what it checks, as `eval scorers` explains it


SCORERS = (
    Scorer("keyword", "must_mention", "the answer mentions any one of must_mention, from a word start, ignoring case"),
    Scorer("exact", "expected", "the answer equals expected, ignoring case, runs of spaces and surrounding punctuation"),
    Scorer("regex", "pattern", "pattern is found anywhere in the answer; start it with (?i) to ignore case"),
    Scorer(
        "judge",
        None,
        "a model group (judge_model) rates the answer from 1 to 5 against the rubric; by default, whether it "
        "gives the same facts as expected. Replies that aren't a single number are counted, never scored",
    ),
)


def mentions(answer: str, options: list[str]) -> bool:
    """Whether `answer` contains any option starting at a word boundary, ignoring case.

    "30 days" doesn't match "130 days", but "until it ship" matches "until it ships".
    """
    text = answer.lower()
    return any(re.search(rf"(?<!\w){re.escape(option.lower())}", text) for option in options)


def normalized(text: str) -> str:
    """Text as the exact scorer compares it: case, runs of whitespace and surrounding punctuation ignored."""
    return " ".join(text.split()).strip(" .,;:!?\"'`").casefold()


def exact(answer: str, expected: str) -> bool:
    return normalized(answer) == normalized(expected)


def matches(answer: str, pattern: str) -> bool:
    """Whether the pattern is found anywhere in the answer; `(?i)` in it ignores case."""
    return re.search(pattern, answer) is not None


# Small judges follow the rubric's wording as much as the answer (qwen2.5:0.5b scored everything 1 or
# everything 5 depending on which end came first), so parse failures are counted instead of hidden.
DEFAULT_RUBRIC = (
    "Does the candidate answer give the same facts as the reference answer? Score it: 5 = same facts, 3 = partly,\n"
    "1 = different or missing."
)
JUDGE_MAX_TOKENS = 10


def judge_prompt(question: str, answer: str, reference: str | None, rubric: str) -> str:
    lines = [f"QUESTION: {question}"]
    if reference is not None:
        lines.append(f"REFERENCE ANSWER: {reference}")
    lines += [f"CANDIDATE ANSWER: {answer}", "", f"{rubric} Reply with the score only."]
    return "\n".join(lines)


def parse_rating(reply: str) -> int | None:
    """The rating if the reply holds exactly one number, from 1 to 5; anything else is a parse failure."""
    numbers = re.findall(r"\d+(?:\.\d+)?", reply)
    return int(numbers[0]) if len(numbers) == 1 and numbers[0] in {"1", "2", "3", "4", "5"} else None


@dataclass(frozen=True)
class Verdict:
    rating: int | None  # None: the reply wasn't a single number from 1 to 5
    reply: str


def judge(client: openai.OpenAI, model: str, prompt: str) -> Verdict:
    response = client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=JUDGE_MAX_TOKENS
    )
    reply = (response.choices[0].message.content or "").strip()
    return Verdict(parse_rating(reply), reply)


def judge_evaluations(verdict: Verdict) -> list[Evaluation]:
    """`judge-parsed` (1/0, with the raw reply as comment) for every answer, and `judge` only when the reply
    parsed, so failures are counted rather than scored."""
    evaluations = [Evaluation(name="judge-parsed", value=0.0 if verdict.rating is None else 1.0, comment=verdict.reply)]
    if verdict.rating is not None:
        evaluations.append(Evaluation(name="judge", value=float(verdict.rating), comment=verdict.reply))
    return evaluations
