"""Eval suite files: `<lab home>/evals/<suite>.toml`, one per suite, written by hand (`eval init` starts one).

Reading is as strict as the lab config's: an unknown key, a wrong type, or a case field no listed
scorer uses is an error naming the file and the key. Every file states its schema `version`.
"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, ValidationError, model_validator

from llm_bonsai.config.toml_file import Table, Upgrades, matching, problem, upgraded
from llm_bonsai.core.evals.scorers import SCORERS, normalized
from llm_bonsai.errors import LabError

FOLDER = "evals"
VERSION = 1
UPGRADES: Upgrades = {}  # empty until the schema first changes
SUITE_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
CASE_ID = re.compile(r"[a-z0-9]([a-z0-9_-]{0,62}[a-z0-9])?")
PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")  # Langfuse's prompt variables: {{input}}

ScorerName = Literal["keyword", "exact", "regex", "judge"]
# Which case field each scorer reads; the judge reads `expected` as its reference, when there is one.
FIELDS = {scorer.name: scorer.field for scorer in SCORERS if scorer.field is not None}


def suite_name(name: str) -> str:
    if not SUITE_NAME.fullmatch(name):
        raise LabError(f"suite name {name!r} must be up to 63 lowercase letters, digits and inner hyphens")
    return name


def not_blank(text: str) -> str:
    if not text.strip():
        raise ValueError("must not be empty")
    return text


def compiles(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError(f"isn't a valid regular expression ({error})") from None
    return pattern


def only_input(template: str) -> str:
    if any(name != "input" for name in PLACEHOLDER.findall(template)):
        raise ValueError("may only use the {{input}} placeholder")
    return template


def at_least_one[T: tuple[object, ...] | None](values: T) -> T:
    if values is not None and not values:
        raise ValueError("must list at least one")
    return values


def comparable(text: str) -> str:
    if not normalized(text):
        raise ValueError("must hold more than punctuation, or every answer that is empty matches it")
    return text


NonBlank = Annotated[str, AfterValidator(not_blank)]
Template = Annotated[str, AfterValidator(only_input)]


class Target(Table):
    """What answers the cases: a model group with the suite's [prompt], or the built-in support assistant."""

    model: str | None = None  # a chat model group of the lab config; None: its default one
    assistant: Literal["baseline", "strict"] | None = None  # the assistant's prompt version


class Prompt(Table):
    """The prompt a model target answers with. Templates fill in each case's input as {{input}}."""

    system: Template | None = None
    user: Template = "{{input}}"
    max_tokens: Annotated[int, Field(gt=0)] = 256

    @model_validator(mode="after")
    def uses_input(self) -> Self:
        if "input" not in PLACEHOLDER.findall(f"{self.system or ''} {self.user}"):
            raise ValueError("must use {{input}} in system or user, or no case's input reaches the model")
        return self


class Case(Table):
    id: Annotated[str, matching(CASE_ID, "up to 64 lowercase letters, digits, inner hyphens and underscores")]
    input: NonBlank
    expected: Annotated[NonBlank, AfterValidator(comparable)] | None = None  # for exact, and the judge's reference
    must_mention: Annotated[tuple[NonBlank, ...] | None, Field(strict=False), AfterValidator(at_least_one)] = (
        None  # any one
    )
    pattern: Annotated[str, AfterValidator(compiles)] | None = None


class Suite(Table):
    version: int
    description: str = ""
    scorers: Annotated[tuple[ScorerName, ...], Field(strict=False), AfterValidator(at_least_one)]
    judge_model: str | None = None  # None: the lab config's default chat model group
    rubric: NonBlank | None = None  # what the judge rates from 1 to 5; None: same facts as `expected`
    target: Target = Target()
    prompt: Prompt | None = None
    cases: Annotated[tuple[Case, ...], Field(strict=False), AfterValidator(at_least_one)]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if len(set(self.scorers)) < len(self.scorers):
            raise ValueError("scorers: each scorer may be listed once")
        if "judge" not in self.scorers:
            for key in ("judge_model", "rubric"):
                if getattr(self, key) is not None:
                    raise ValueError(f"{key}: is only for the judge, which scorers doesn't list")
        if self.target.assistant is None and self.prompt is None:
            raise ValueError("a [prompt] is required with a model target (or set target.assistant)")
        if self.target.assistant is not None and self.prompt is not None:
            raise ValueError("[prompt] is for a model target; the assistant brings its own prompt")
        ids = [case.id for case in self.cases]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ValueError(f"cases: each id must be unique, but {', '.join(repeated)} repeats")
        # A scorer grades the cases that set its field, so one listed for none of them would grade nothing.
        for scorer, field in FIELDS.items():
            if scorer in self.scorers and all(getattr(case, field) is None for case in self.cases):
                raise ValueError(f"scorers lists {scorer}, but no case sets {field}, which it reads")
        for i, case in enumerate(self.cases):
            for field in ("must_mention", "pattern"):
                scorer = next(s for s, f in FIELDS.items() if f == field)
                if getattr(case, field) is not None and scorer not in self.scorers:
                    raise ValueError(f"cases[{i}] ({case.id}): {field} is set, but scorers doesn't list {scorer}")
            if "judge" in self.scorers and self.rubric is None and case.expected is None:
                raise ValueError(
                    f"cases[{i}] ({case.id}): expected is required by the judge's default rubric, which compares "
                    "the answer with it; set expected, or a rubric of your own"
                )
            if case.expected is not None and not {"exact", "judge"} & set(self.scorers):
                raise ValueError(f"cases[{i}] ({case.id}): expected is set, but scorers lists neither exact nor judge")
        return self


@dataclass(frozen=True)
class SuiteFile:
    name: str
    path: Path  # where errors point: the file, or the module that defines a built-in suite
    suite: Suite
    langfuse_name: str  # the suite's prompt and dataset in Langfuse


def folder(home: Path) -> Path:
    return home / FOLDER


def path_of(home: Path, name: str) -> Path:
    return folder(home) / f"{suite_name(name)}.toml"


def read(path: Path) -> SuiteFile:
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise LabError(f"{path}: {error}") from error
    try:
        suite = Suite.model_validate(upgraded(path, raw, VERSION, UPGRADES)[0])
    except ValidationError as error:
        raise problem(path, error, Suite) from None
    return SuiteFile(path.stem, path, suite, f"eval-{path.stem}")


def load(home: Path, name: str) -> SuiteFile:
    path = path_of(home, name)
    if not path.is_file():
        raise LabError(f"no suite {name!r}: {path} doesn't exist; `llm-bonsai eval init {name}` writes one")
    return read(path)


def every(home: Path) -> list[tuple[Path, SuiteFile | LabError]]:
    """Every suite file in the lab home, read, or the error that stopped it."""
    found: list[tuple[Path, SuiteFile | LabError]] = []
    for path in sorted(folder(home).glob("*.toml")):
        try:
            found.append((path, read(path)))
        except LabError as error:
            found.append((path, error))
    return found


def write_starter(home: Path, name: str) -> Path:
    """A commented suite to edit; never over an existing one."""
    path = path_of(home, name)
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(STARTER.replace("{suite}", name))
    return path


STARTER = f"""\
# An eval suite: cases, a target that answers them, and scorers that grade the answers.
# `llm-bonsai eval run {{suite}}` runs it as a Langfuse experiment. Edit this file and run it again:
# a changed prompt becomes a new prompt version, and each run links a comparison with the previous one.
version = {VERSION}
description = "Capital cities, answered with the city alone"

# Each scorer grades the cases that set the field it reads; `llm-bonsai eval scorers` explains them.
# keyword: the answer mentions one of must_mention. exact: it is `expected` (ignoring case, spacing and
# surrounding punctuation). regex: `pattern` is found in it. judge: a model group rates it from 1 to 5.
scorers = ["exact", "keyword", "regex", "judge"]
# judge_model = "chat-small"   # default: the lab config's default chat model group
# rubric = "Is the candidate answer polite? Score it: 5 = very, 3 = neutral, 1 = rude."
#                              # default: whether it gives the same facts as `expected`

[target]
# model = "chat-small"         # a chat model group from the lab config; default: its default one
# assistant = "baseline"       # or the built-in support assistant ("baseline" or "strict"), without [prompt]

[prompt]
system = "Answer with the name of the city only, nothing else."
user = "What is the capital of {{{{input}}}}?"
# max_tokens = 256

[[cases]]
id = "france"
input = "France"
expected = "Paris"
must_mention = ["Paris"]

[[cases]]
id = "australia"                 # small models often say Sydney
input = "Australia"
expected = "Canberra"
must_mention = ["Canberra"]

[[cases]]
id = "switzerland"               # "Berne" fails exact but passes keyword
input = "Switzerland"
expected = "Bern"
must_mention = ["Bern"]

[[cases]]
id = "canada"
input = "Canada"
expected = "Ottawa"
must_mention = ["Ottawa"]
pattern = "(?i)^ottawa\\\\.?$"     # regex: the city alone, at most a full stop after it
"""
