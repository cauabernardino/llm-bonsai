"""Eval suites: what a suite file may say, how its cases reach Langfuse, and what a run reports."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, get_args

import langfuse as lf
import openai
import pytest
from langfuse.api import DatasetStatus, NotFoundError

from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.assistant import Variant
from llm_bonsai.core.evals import scorers, suite
from llm_bonsai.core.evals.run import (
    CaseResult,
    Changes,
    RunResult,
    case_id,
    describe_changes,
    ensure_dataset,
    ensure_suite_prompt,
    evaluators,
    item_id,
    judge_warnings,
    keyword,
    plan,
    previous_experiment,
    regex,
    summary,
)
from llm_bonsai.core.probes import evaluation
from llm_bonsai.errors import LabError

STARTER = suite.STARTER.replace("{suite}", "capitals")


def write(tmp_path: Path, text: str, name: str = "demo") -> Path:
    path = tmp_path / suite.FOLDER / f"{name}.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def problem_with(tmp_path: Path, text: str) -> str:
    with pytest.raises(LabError) as raised:
        suite.read(write(tmp_path, text))
    return str(raised.value)


MINIMAL = """version = 1
scorers = ["keyword"]
[prompt]
system = "Be brief."
[[cases]]
id = "one"
input = "Hello"
must_mention = ["hi"]
"""


def test_the_starter_is_a_valid_suite(tmp_path: Path) -> None:
    found = suite.read(write(tmp_path, STARTER, "capitals")).suite
    assert found.scorers == ("exact", "keyword", "regex", "judge")
    assert found.prompt is not None and found.prompt.user == "What is the capital of {{input}}?"
    assert [case.id for case in found.cases] == ["france", "australia", "switzerland", "canada"]
    assert found.cases[2].must_mention == ("Bern",)
    pattern = found.cases[3].pattern  # the one case the regex scorer grades
    assert pattern is not None and scorers.matches("Ottawa.", pattern)
    assert not scorers.matches("The capital of Canada is Ottawa.", pattern)
    assert all(case.pattern is None for case in found.cases[:3])


def test_init_writes_once_and_list_shows_broken_files(tmp_path: Path) -> None:
    path = suite.write_starter(tmp_path, "capitals")
    assert path == tmp_path / "evals" / "capitals.toml"
    with pytest.raises(LabError, match="already exists"):
        suite.write_starter(tmp_path, "capitals")
    with pytest.raises(LabError, match="lowercase letters"):
        suite.write_starter(tmp_path, "Capitals")
    write(tmp_path, "version = 1\n", "broken")
    found = dict((path.stem, read) for path, read in suite.every(tmp_path))
    assert isinstance(found["capitals"], suite.SuiteFile)
    assert isinstance(found["broken"], LabError)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (MINIMAL.replace("version = 1\n", ""), "no schema version"),
        (MINIMAL.replace("version = 1", "version = 2"), "reads up to version 1"),
        (MINIMAL + "temperature = 0\n", "unknown key cases[0].temperature (expected one of: id, input"),
        (MINIMAL.replace('must_mention = ["hi"]\n', ""), "scorers lists keyword, but no case sets must_mention"),
        (MINIMAL + 'pattern = "x"\n', "cases[0] (one): pattern is set, but scorers doesn't list regex"),
        (MINIMAL + 'expected = "hi"\n', "expected is set, but scorers lists neither exact nor judge"),
        (MINIMAL + '[[cases]]\nid = "one"\ninput = "x"\nmust_mention = ["y"]\n', "each id must be unique, but one"),
        (MINIMAL.replace('scorers = ["keyword"]', 'scorers = ["keyword"]\nrubric = "Polite?"'), "rubric: is only"),
        (MINIMAL.replace('scorers = ["keyword"]', 'scorers = ["vibes"]'), "scorers[0] should be 'keyword'"),
        (MINIMAL.replace('[prompt]\nsystem = "Be brief."\n', ""), "a [prompt] is required with a model target"),
        (MINIMAL.replace("[prompt]", '[target]\nassistant = "strict"\n[prompt]'), "the assistant brings its own"),
        (MINIMAL.replace("Be brief.", "Hi {{name}}"), "prompt.system may only use the {{input}} placeholder"),
        (MINIMAL.replace('system = "Be brief."', 'user = "no input"'), "must use {{input}} in system or user"),
        (MINIMAL.replace("must_mention", 'pattern = "("\nmust_mention'), "cases[0].pattern isn't a valid regular"),
        (MINIMAL.replace('id = "one"', 'id = "One Case"'), "cases[0].id must be up to 64 lowercase"),
        (MINIMAL.replace('must_mention = ["hi"]', "must_mention = []"), "cases[0].must_mention must list at least one"),
        (MINIMAL.replace('["keyword"]', '["keyword", "judge"]'), "expected is required by the judge's default rubric"),
        (MINIMAL.replace('["keyword"]', '["exact"]').replace('must_mention = ["hi"]', 'expected = "."'), "more than"),
    ],
)
def test_a_suite_file_is_read_strictly(tmp_path: Path, text: str, message: str) -> None:
    assert message in problem_with(tmp_path, text)


def test_a_scorer_grades_only_the_cases_that_set_its_field() -> None:
    assert keyword(output="Paris", expected_output={"expected": "Paris"}) == []
    assert regex(output="Paris", expected_output={"must_mention": ["Paris"]}) == []
    [graded] = regex(output="Paris.", expected_output={"pattern": "^Paris\\.$"})
    assert (graded.name, graded.value) == ("regex", 1.0)
    assert {scorer.name for scorer in scorers.SCORERS} == set(get_args(suite.ScorerName))


def test_exact_ignores_case_spacing_and_surrounding_punctuation() -> None:
    assert scorers.exact("  paris. ", "Paris")
    assert scorers.exact('"New  York!"', "new york")
    assert not scorers.exact("The capital is Paris.", "Paris")
    assert not scorers.exact("Berne", "Bern")


def test_the_judge_prompt_is_the_probes_own() -> None:
    # `probe eval`'s prompt before the scorers were shared: its wording decides what a small judge says.
    before = (
        "QUESTION: Q?\nREFERENCE ANSWER: R.\nCANDIDATE ANSWER: A.\n\n"
        "Does the candidate answer give the same facts as the reference answer? Score it: 5 = same facts, 3 = partly,\n"
        "1 = different or missing. Reply with the score only."
    )
    assert scorers.judge_prompt("Q?", "A.", "R.", scorers.DEFAULT_RUBRIC) == before
    assert "REFERENCE" not in scorers.judge_prompt("Q?", "A.", None, "Polite? 5 = very, 1 = rude.")


CONFIG = LabConfig.model_validate(
    {
        "models": [
            {"name": "vectors", "ollama": "all-minilm", "kind": "embed"},
            {"name": "small", "ollama": "qwen2.5:0.5b", "kind": "chat"},
            {"name": "large", "ollama": "qwen2.5:3b", "kind": "chat"},
        ],
        "teams": [{"alias": "search", "models": ["small"], "members": [{"name": "joe"}]}],
    }
)


def suite_file(tmp_path: Path, text: str = MINIMAL) -> suite.SuiteFile:
    return suite.read(write(tmp_path, text))


def test_the_plan_defaults_to_the_default_chat_group_and_checks_the_key(tmp_path: Path) -> None:
    judged = MINIMAL.replace('scorers = ["keyword"]', 'scorers = ["keyword", "judge"]\nrubric = "Polite? 5 = very."')
    found = plan(CONFIG, suite_file(tmp_path, judged), "search/joe")
    assert (found.model, found.judge_model, found.env_var) == ("small", "small", "LITELLM_KEY_SEARCH_JOE")
    assert (
        found.warnings
        and "grades its own answers; set judge_model to another chat model group (large)" in (found.warnings[0])
    )
    with pytest.raises(LabError, match="search's key may not use large"):
        plan(CONFIG, suite_file(tmp_path, judged.replace("[prompt]", '[target]\nmodel = "large"\n[prompt]')), "search")
    with pytest.raises(LabError, match="'vectors' isn't a chat model group of the lab config"):
        plan(
            CONFIG, suite_file(tmp_path, MINIMAL.replace("[prompt]", '[target]\nmodel = "vectors"\n[prompt]')), "search"
        )
    assert plan(CONFIG, suite_file(tmp_path), "search").judge_model is None


def test_the_judge_warning_says_whether_there_is_another_group() -> None:
    assert judge_warnings("small", "large", ["small", "large"]) == []
    assert judge_warnings("small", None, ["small"]) == []
    assert "no other chat model group" in judge_warnings("small", "small", ["small"])[0]


class FakeSdk:
    """Langfuse's dataset calls, on a dict of items."""

    def __init__(self, items: dict[str, dict[str, Any]] | None = None) -> None:
        self.items = items
        self.writes: list[str] = []

    def get_dataset(self, name: str) -> Any:
        if self.items is None:
            raise NotFoundError(body=None)
        items = [SimpleNamespace(id=id_, **fields) for id_, fields in reversed(self.items.items())]  # newest first
        return SimpleNamespace(id="ds", created_at=datetime(2026, 1, 1, tzinfo=UTC), items=items)

    def create_dataset(self, **kwargs: Any) -> None:
        self.items = {}

    def create_dataset_item(self, *, dataset_name: str, id: str, **fields: Any) -> None:
        assert self.items is not None
        self.items[id] = fields
        self.writes.append(f"{id} {fields['status']}")


def ensure(sdk: FakeSdk, suite_file: suite.SuiteFile) -> tuple[Any, Changes]:
    return ensure_dataset(cast(lf.Langfuse, sdk), suite_file)


TWO_CASES = MINIMAL + '[[cases]]\nid = "two"\ninput = "Bye"\nmust_mention = ["bye"]\n'


def test_the_dataset_follows_the_file_and_archives_removed_cases(tmp_path: Path) -> None:
    sdk = FakeSdk()
    dataset, changes = ensure(sdk, suite_file(tmp_path, TWO_CASES))
    assert changes == Changes(added=("one", "two"))
    assert [item.id for item in dataset.items] == ["eval-demo.one", "eval-demo.two"]  # the file's order

    sdk.writes.clear()
    _, changes = ensure(sdk, suite_file(tmp_path, TWO_CASES))
    assert changes == Changes() and sdk.writes == []  # nothing changed, nothing written

    edited = MINIMAL.replace('input = "Hello"', 'input = "Hello there"')
    dataset, changes = ensure(sdk, suite_file(tmp_path, edited))
    assert changes == Changes(changed=("one",), archived=("two",))
    assert [item.id for item in dataset.items] == ["eval-demo.one"]
    assert sdk.items is not None and sdk.items["eval-demo.two"]["status"] == DatasetStatus.ARCHIVED

    restored = edited.replace("Hello there", "Hello") + TWO_CASES[len(MINIMAL) :]
    _, changes = ensure(sdk, suite_file(tmp_path, restored))
    assert changes == Changes(changed=("one",), restored=("two",))


def test_no_two_suites_share_an_item_id(tmp_path: Path) -> None:
    # Hyphens in both suite names and case ids would make "a" + "b-c" and "a-b" + "c" the same id.
    first = suite.read(write(tmp_path, MINIMAL.replace('id = "one"', 'id = "b-c"'), "a"))
    second = suite.read(write(tmp_path, MINIMAL.replace('id = "one"', 'id = "c"'), "a-b"))
    assert item_id(first, first.suite.cases[0]) != item_id(second, second.suite.cases[0])
    assert case_id(first, item_id(first, first.suite.cases[0])) == "b-c"


def test_the_previous_run_is_the_latest_started_not_the_latest_touched() -> None:
    def experiment(id_: str, day: int, assistant: str | None = None) -> SimpleNamespace:
        metadata = {"assistant": assistant} if assistant else None
        return SimpleNamespace(id=id_, start_time=datetime(2026, 11, day, tzinfo=UTC), metadata=metadata)

    listed = [
        experiment("old-but-rescored", 1, "strict"),
        experiment("newest", 3),
        experiment("middle", 2, "strict"),
    ]

    def listing(found: list[SimpleNamespace]) -> Callable[..., SimpleNamespace]:
        def list_experiments(**kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(data=found)

        return list_experiments

    experiments = SimpleNamespace(list=listing(listed))
    sdk = cast(lf.Langfuse, SimpleNamespace(api=SimpleNamespace(experiments=experiments)))
    dataset = cast(Any, SimpleNamespace(id="ds", created_at=datetime(2026, 1, 1, tzinfo=UTC)))
    assert previous_experiment(sdk, dataset) == "newest"
    assert previous_experiment(sdk, dataset, {"assistant": "strict"}) == "middle"
    assert previous_experiment(sdk, dataset, {"assistant": "baseline"}) is None
    experiments.list = listing([])
    assert previous_experiment(sdk, dataset) is None


class FakePrompts:
    """Langfuse's prompt calls: the latest version, and new versions as they're created."""

    def __init__(self) -> None:
        self.versions: list[SimpleNamespace] = []

    def get_prompt(self, name: str, **kwargs: Any) -> SimpleNamespace:
        if not self.versions:
            raise NotFoundError(body=None)
        return self.versions[-1]

    def create_prompt(self, *, name: str, prompt: Any, config: Any, **kwargs: Any) -> SimpleNamespace:
        self.versions.append(SimpleNamespace(name=name, prompt=prompt, config=config, version=len(self.versions) + 1))
        return self.versions[-1]


def test_a_prompt_version_is_made_only_when_the_prompt_or_its_settings_change(tmp_path: Path) -> None:
    sdk = FakePrompts()

    def ensure(model: str = "small", text: str = MINIMAL) -> tuple[int, bool]:
        demo = suite_file(tmp_path, text)
        assert demo.suite.prompt is not None
        prompt, created = ensure_suite_prompt(cast(lf.Langfuse, sdk), demo, demo.suite.prompt, model)
        return prompt.version, created

    assert ensure() == (1, True)
    assert ensure() == (1, False)
    assert ensure(model="large") == (2, True)  # the model is part of the prompt's settings
    assert ensure(model="large", text=MINIMAL.replace("Be brief.", "Be very brief.")) == (3, True)
    assert ensure(
        model="large",
        text=MINIMAL.replace("[prompt]", "[prompt]\nmax_tokens = 9").replace("Be brief.", "Be very brief."),
    ) == (4, True)


def result(*cases: CaseResult, total: int | None = None) -> RunResult:
    return RunResult("run", "exp", None, list(cases), total if total is not None else len(cases))


def case(id_: str, reply: str | None = None, **scores: float) -> CaseResult:
    return CaseResult(id_, "in", "out", scores, reply)


def test_the_summary_counts_passes_ratings_and_parse_failures() -> None:
    lines = summary(
        result(
            case("a", "5", keyword=1.0, regex=1.0, judge=5.0),
            case("b", "3", keyword=0.0, judge=3.0),
            case("c", "five", keyword=1.0),
            total=4,
        ),
        ("keyword", "regex", "judge"),
        "small",
    )
    assert lines == [
        "1 of 4 cases failed (error or timeout) and have no scores.",
        "keyword: 2 of 3 answers pass.",
        "regex: 1 of 1 answer pass.",  # only one case sets a pattern
        "judge (small, 1–5): mean 4.0 over 2 answers; 1 reply was not a single number 1–5.",
    ]
    assert summary(result(case("a", "great")), ("judge",), "small") == [
        "judge (small, 1–5): no reply was a single number 1–5, so there is no judge score."
    ]
    # A judge call that failed has no reply at all: an error, not a parse failure.
    assert summary(result(case("a", "4", judge=4.0), case("b")), ("judge",), "small") == [
        "judge: no reply for 1 of 2 answers (an error).",
        "judge (small, 1–5): mean 4.0 over 1 answer.",
    ]


def test_changes_are_described_before_the_scores() -> None:
    assert describe_changes(Changes()) == []
    assert describe_changes(Changes(prompt_version=3, added=("a",), restored=("d",), archived=("b", "c"))) == [
        "the prompt changed, so it is now version 3",
        "1 case added: a",
        "1 case restored: d",
        "2 cases archived: b, c",
    ]


def test_probe_eval_is_a_built_in_suite_on_the_assistant() -> None:
    built_in = evaluation.suite(Variant.strict)
    assert built_in.langfuse_name == "support-faq" and built_in.suite.target.assistant == "strict"
    assert item_id(built_in, built_in.suite.cases[0]) == "support-faq.refund-window"
    client = cast(openai.OpenAI, None)
    assert len(evaluators(built_in, client, judge_model="chat-small")) == 2
    assert evaluators(built_in, client, judge_model=None) == [keyword]


def test_the_default_lab_config_can_run_the_built_in_suite() -> None:
    planned_run = plan(LabConfig(), evaluation.suite(Variant.baseline), "support-bot")
    assert (planned_run.model, planned_run.judge_model) == ("chat-small", "chat-small")
