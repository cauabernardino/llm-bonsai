"""Running an eval suite: bring its prompt and dataset in Langfuse up to date, then run one experiment.

A suite's prompt (`eval-<suite>`) gets a new version only when its messages or settings change, and
its dataset (`eval-<suite>`) is written only where cases changed: removed cases are archived, so
earlier runs keep their items. Each run is compared with the suite's previous one.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import langfuse as lf
import openai
from langfuse import Evaluation
from langfuse.api import DatasetStatus, NotFoundError
from langfuse.experiment import ExperimentItemResult
from langfuse.model import ChatMessageDict, ChatMessageWithPlaceholdersDict, ChatPromptClient
from openai.types.chat import ChatCompletionMessageParam

from llm_bonsai.clients.lab import Lab
from llm_bonsai.clients.langfuse import find_prompt
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.assistant import PROMPT_NAME, SupportAssistant, Variant, ensure_prompt, messages
from llm_bonsai.core.evals import scorers
from llm_bonsai.core.evals.suite import Case, Prompt, SuiteFile
from llm_bonsai.core.teams import key_holder, planned
from llm_bonsai.errors import LabError

if TYPE_CHECKING:  # the SDK doesn't re-export it, so it can only come from its private package
    from langfuse._client.datasets import DatasetClient  # pyright: ignore[reportMissingTypeStubs]

LATEST = "latest"  # the label Langfuse moves to each new prompt version
# Built through the constructor: the generated enum's members type as plain str.
ACTIVE, ARCHIVED = DatasetStatus("ACTIVE"), DatasetStatus("ARCHIVED")


@dataclass(frozen=True)
class Plan:
    """What a run will use, checked against the lab config before anything is sent."""

    suite: SuiteFile
    as_: str  # whose key: a team, or team/member
    env_var: str
    model: str  # the target's model group
    judge_model: str | None  # None: the suite doesn't use the judge
    warnings: tuple[str, ...] = ()


def plan(config: LabConfig, suite: SuiteFile, as_: str) -> Plan:
    chat_groups = config.chat_groups
    holder = key_holder(planned(config), as_)
    s = suite.suite
    model = s.target.model or config.default_chat
    judge_model = (s.judge_model or config.default_chat) if "judge" in s.scorers else None
    for role, group in (("target.model", model), ("judge_model", judge_model)):
        if group is None:
            continue
        if group not in chat_groups:
            raise LabError(
                f"{suite.path}: {role} {group!r} isn't a chat model group of the lab config "
                f"(it has {', '.join(chat_groups)})"
            )
        if group not in holder.models:
            raise LabError(f"{as_}'s key may not use {group} ({role}); pick another key with --as")
    return Plan(
        suite,
        as_,
        holder.env_var,
        model,
        judge_model,
        tuple(judge_warnings(model, judge_model, config.local_chat_groups)),
    )


def judge_warnings(model: str, judge_model: str | None, free_groups: list[str]) -> list[str]:
    """`free_groups` are the ones to suggest: Ollama's, since a provider's would cost money on every case."""
    if judge_model != model:
        return []
    others = [group for group in free_groups if group != model]
    fix = (
        f"set judge_model to another chat model group ({', '.join(others)}) for a second opinion"
        if others
        else "the lab config has no other chat model group to judge with"
    )
    return [f"the judge is the target's own model group, {model}, so it grades its own answers; {fix}."]


def item_id(suite: SuiteFile, case: Case) -> str:
    # Dataset item ids are unique across the project, not just within a dataset. Neither a suite's name in
    # Langfuse nor a case id may hold a dot, so no two suites' items can share an id.
    return f"{suite.langfuse_name}.{case.id}"


def case_id(suite: SuiteFile, item_id: str) -> str:
    return item_id.removeprefix(f"{suite.langfuse_name}.")


def expected_output(case: Case) -> dict[str, Any]:
    fields = {"expected": case.expected, "must_mention": list(case.must_mention or ()) or None, "pattern": case.pattern}
    return {key: value for key, value in fields.items() if value is not None}


@dataclass(frozen=True)
class Changes:
    """What a run changed in Langfuse before it started."""

    prompt_version: int | None = None  # a new version of the suite's prompt
    added: tuple[str, ...] = ()  # case ids
    changed: tuple[str, ...] = ()
    restored: tuple[str, ...] = ()  # archived by an earlier run, back in the file
    archived: tuple[str, ...] = ()


def ensure_dataset(sdk: lf.Langfuse, suite: SuiteFile) -> tuple["DatasetClient", Changes]:
    """The suite's dataset with exactly its cases active, in the file's order; only changed items are written."""
    name = suite.langfuse_name
    try:
        existing = {item.id: item for item in sdk.get_dataset(name).items}
    except NotFoundError:
        sdk.create_dataset(name=name, description=suite.suite.description or f"Eval suite {suite.name}")
        existing = {}
    wanted = {item_id(suite, case): case for case in suite.suite.cases}
    added: list[str] = []
    changed: list[str] = []
    restored: list[str] = []
    for id_, case in wanted.items():
        item = existing.get(id_)
        new_input, new_expected = {"input": case.input}, expected_output(case)
        if item is None or item.input != new_input or item.expected_output != new_expected or item.status != ACTIVE:
            sdk.create_dataset_item(
                dataset_name=name, id=id_, input=new_input, expected_output=new_expected, status=ACTIVE
            )
            if item is None:
                added.append(case.id)
            else:
                (changed if item.status == ACTIVE else restored).append(case.id)
    archived: list[str] = []
    for id_, item in existing.items():
        if id_ not in wanted and item.status == ACTIVE:
            archived.append(case_id(suite, id_))
            sdk.create_dataset_item(
                dataset_name=name,
                id=id_,
                input=item.input,
                expected_output=item.expected_output,
                status=ARCHIVED,
            )
    dataset = sdk.get_dataset(name)
    order = {id_: n for n, id_ in enumerate(wanted)}
    dataset.items = sorted((item for item in dataset.items if item.id in wanted), key=lambda item: order[item.id])
    return dataset, Changes(
        added=tuple(added), changed=tuple(changed), restored=tuple(restored), archived=tuple(archived)
    )


def prompt_messages(prompt: Prompt) -> list[ChatMessageDict | ChatMessageWithPlaceholdersDict]:
    user: ChatMessageDict = {"role": "user", "content": prompt.user}
    if prompt.system is None:
        return [user]
    system: ChatMessageDict = {"role": "system", "content": prompt.system}
    return [system, user]


def ensure_suite_prompt(
    sdk: lf.Langfuse, suite: SuiteFile, prompt: Prompt, model: str
) -> tuple[ChatPromptClient, bool]:
    """The latest version of the suite's prompt, or a new one if the file's messages or settings differ;
    and whether it is new."""
    name = suite.langfuse_name
    wanted = prompt_messages(prompt)
    config = {"model": model, "max_tokens": prompt.max_tokens, "temperature": 0}
    current = find_prompt(sdk, name, LATEST)
    if current is not None and messages(current.prompt) == messages(wanted) and current.config == config:
        return current, False
    created = sdk.create_prompt(
        name=name, prompt=wanted, config=config, type="chat", commit_message=f"from {suite.path.name} (llm-bonsai)"
    )
    return created, True


Answer = Callable[[str], str]


def model_target(sdk: lf.Langfuse, client: openai.OpenAI, prompt: ChatPromptClient, model: str, user: str) -> Answer:
    max_tokens = int(prompt.config["max_tokens"])

    def answer(text: str) -> str:
        messages = cast(list[ChatCompletionMessageParam], prompt.compile(input=text))
        with sdk.start_as_current_observation(
            name="answer",
            as_type="generation",
            input=messages,
            model=model,
            model_parameters={"temperature": 0, "max_tokens": max_tokens},
            prompt=prompt,  # links the prompt version to the generation
        ) as generation:
            # The gateway's own generation nests under this one through the traceparent, with tokens and cost.
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                extra_headers={"traceparent": f"00-{generation.trace_id}-{generation.id}-01"},
                temperature=0,
                max_tokens=max_tokens,
                user=user,
            )
            reply = (response.choices[0].message.content or "").strip()
            generation.update(output=reply)
        return reply

    return answer


# Each returns no score for a case that doesn't set the field it reads.
def keyword(*, output: Any, expected_output: Any, **kwargs: Any) -> list[Evaluation]:
    options: list[str] | None = expected_output.get("must_mention")
    if options is None:
        return []
    hit = scorers.mentions(str(output), options)
    return [Evaluation(name="keyword", value=float(hit), comment=f"looked for: {' / '.join(options)}")]


def exact(*, output: Any, expected_output: Any, **kwargs: Any) -> list[Evaluation]:
    expected: str | None = expected_output.get("expected")
    if expected is None:
        return []
    return [
        Evaluation(name="exact", value=float(scorers.exact(str(output), expected)), comment=f"expected: {expected}")
    ]


def regex(*, output: Any, expected_output: Any, **kwargs: Any) -> list[Evaluation]:
    pattern: str | None = expected_output.get("pattern")
    if pattern is None:
        return []
    return [Evaluation(name="regex", value=float(scorers.matches(str(output), pattern)), comment=f"pattern: {pattern}")]


def judge_with(client: openai.OpenAI, model: str, rubric: str) -> Callable[..., list[Evaluation]]:
    def judge(*, input: Any, output: Any, expected_output: Any, **kwargs: Any) -> list[Evaluation]:
        prompt = scorers.judge_prompt(input["input"], str(output), expected_output.get("expected"), rubric)
        return scorers.judge_evaluations(scorers.judge(client, model, prompt))

    return judge


def evaluators(suite: SuiteFile, client: openai.OpenAI, judge_model: str | None) -> list[Callable[..., Any]]:
    """One Langfuse evaluator per listed scorer, each reading its field of the item's expected output.
    Without a judge model group, the judge is left out."""
    available: dict[str, Callable[..., Any]] = {"keyword": keyword, "exact": exact, "regex": regex}
    if judge_model is not None:
        available["judge"] = judge_with(client, judge_model, suite.suite.rubric or scorers.DEFAULT_RUBRIC)
    return [available[scorer] for scorer in suite.suite.scorers if scorer in available]


@dataclass(frozen=True)
class CaseResult:
    id: str
    input: str
    answer: str
    scores: dict[str, float]  # keyword/exact/regex: 1 or 0, absent for a case without their field; judge: the rating
    judge_reply: str | None  # None when the suite doesn't use the judge, or the judge's call failed


@dataclass(frozen=True)
class RunResult:
    run_name: str
    experiment_id: str
    previous_id: str | None  # the suite's latest run before this one, to compare with
    results: list[CaseResult]  # in the suite's case order; cases whose task failed are missing
    cases: int  # how many cases ran


def previous_experiment(
    sdk: lf.Langfuse, dataset: "DatasetClient", where: Mapping[str, str] | None = None
) -> str | None:
    """The dataset's most recently started experiment, of those whose metadata has `where`'s values.
    The API orders by latest activity, which a late score on an old run would change, so the start time
    decides."""
    found = sdk.api.experiments.list(
        from_start_time=dataset.created_at, dataset_id=dataset.id, fields="core,metadata", limit=100
    ).data
    wanted = where or {}
    matching = [e for e in found if all((e.metadata or {}).get(k) == v for k, v in wanted.items())]
    return max(matching, key=lambda experiment: experiment.start_time).id if matching else None


def case_result(suite: SuiteFile, result: ExperimentItemResult) -> CaseResult:
    item = result.item
    assert not isinstance(item, dict), "the experiment runs on a Langfuse dataset, so items are DatasetItems"
    evaluations = {evaluation.name: evaluation for evaluation in result.evaluations}
    scores = {name: float(e.value) for name, e in evaluations.items() if name != "judge-parsed"}
    parsed = evaluations.get("judge-parsed")
    return CaseResult(
        id=case_id(suite, item.id),
        input=item.input["input"],
        answer=str(result.output),
        scores=scores,
        judge_reply=parsed.comment if parsed else None,
    )


@dataclass(frozen=True)
class Prepared:
    """A run ready to start: the suite's prompt and dataset are up to date in Langfuse."""

    plan: Plan
    target: str  # as the output names it: "prompt eval-capitals v3 on chat-small"
    answer: Answer
    client: openai.OpenAI
    dataset: "DatasetClient"
    previous_id: str | None
    changes: Changes


def prepare(lab: Lab, planned_run: Plan, compare_with: Mapping[str, str] | None = None) -> Prepared:
    """`compare_with` picks the previous run by its metadata (see `run`); by default, the latest one."""
    suite, s = planned_run.suite, planned_run.suite.suite
    lab.gateway.require()
    sdk = lab.langfuse.sdk
    client = lab.gateway.client_as(planned_run.env_var, timeout_s=120)
    answer: Answer
    new_version: int | None = None
    if s.target.assistant is not None:
        variant = Variant(s.target.assistant)
        assistant = SupportAssistant(sdk, client, ensure_prompt(sdk, variant), planned_run.model)
        target = f"assistant, prompt {PROMPT_NAME} v{assistant.prompt.version} ({variant}) on {planned_run.model}"

        def ask_assistant(text: str) -> str:
            return assistant.answer(text).text

        answer = ask_assistant
    else:
        assert s.prompt is not None, "the suite requires a [prompt] without an assistant target"
        prompt, created = ensure_suite_prompt(sdk, suite, s.prompt, planned_run.model)
        new_version = prompt.version if created else None
        target = f"prompt {prompt.name} v{prompt.version} on {planned_run.model}"
        answer = model_target(sdk, client, prompt, planned_run.model, planned_run.as_)
    dataset, changes = ensure_dataset(sdk, suite)
    previous = previous_experiment(sdk, dataset, compare_with)
    changes = Changes(new_version, changes.added, changes.changed, changes.restored, changes.archived)
    return Prepared(planned_run, target, answer, client, dataset, previous, changes)


def run(prepared: Prepared, on_case: Callable[[Case], None]) -> RunResult:
    """Run as one experiment; `on_case` hears of each case as it starts."""
    planned_run = prepared.plan
    suite, s = planned_run.suite, planned_run.suite.suite
    by_id = {item_id(suite, case): case for case in s.cases}
    # Unique per run: runs with the same name on one dataset merge into one experiment.
    variant = f" {s.target.assistant}" if s.target.assistant else ""
    run_name = f"{suite.name}{variant} ({datetime.now(UTC):%m-%d %H:%M:%S} UTC)"
    experiment_id = lf.Langfuse.create_trace_id()
    without_judge = [scorer for scorer in s.scorers if scorer != "judge"]

    def task(*, item: Any, **kwargs: Any) -> str:
        on_case(by_id[item.id])
        return prepared.answer(item.input["input"])

    # One at a time: the task is synchronous, and a CPU-bound model server gains little from parallel requests.
    result = prepared.dataset.run_experiment(
        name=f"{suite.name} eval",
        run_name=run_name,
        description=f"{prepared.target}; scored by {', '.join(s.scorers if planned_run.judge_model else without_judge)}"
        + (f" ({planned_run.judge_model} judge)" if planned_run.judge_model else ""),
        task=task,
        evaluators=evaluators(suite, prepared.client, planned_run.judge_model),
        max_concurrency=1,
        experiment_id=experiment_id,
        metadata={
            "suite": suite.name,
            "target": prepared.target,
            "as": planned_run.as_,
            **({"assistant": s.target.assistant} if s.target.assistant else {}),
            "experiment_id": experiment_id,
        },
    )
    order = {case.id: n for n, case in enumerate(s.cases)}
    results = sorted((case_result(suite, r) for r in result.item_results), key=lambda r: order.get(r.id, len(order)))
    return RunResult(run_name, experiment_id, prepared.previous_id, results, len(prepared.dataset.items))


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def summary(result: RunResult, scorer_names: tuple[str, ...], judge_model: str | None) -> list[str]:
    """One line per scorer, from this run's numbers alone."""
    lines: list[str] = []
    done = result.results
    if len(done) < result.cases:
        lines.append(
            f"{result.cases - len(done)} of {result.cases} cases failed (error or timeout) and have no scores."
        )
    for scorer in scorer_names:
        if scorer != "judge":
            graded = [r.scores[scorer] for r in done if scorer in r.scores]
            lines.append(f"{scorer}: {sum(score == 1.0 for score in graded)} of {plural(len(graded), 'answer')} pass.")
            continue
        ratings = [r.scores["judge"] for r in done if "judge" in r.scores]
        replied = [r for r in done if r.judge_reply is not None]
        unparsed = len(replied) - len(ratings)
        if len(replied) < len(done):
            lines.append(f"judge: no reply for {len(done) - len(replied)} of {plural(len(done), 'answer')} (an error).")
        failures = ""
        if unparsed:
            failures = f"; {unparsed} {'reply was' if unparsed == 1 else 'replies were'} not a single number 1–5"
        if not ratings:
            lines.append(f"judge ({judge_model}, 1–5): no reply was a single number 1–5, so there is no judge score.")
        else:
            mean = sum(ratings) / len(ratings)
            lines.append(
                f"judge ({judge_model}, 1–5): mean {mean:.1f} over {plural(len(ratings), 'answer')}{failures}."
            )
    return lines


def describe_changes(changes: Changes) -> list[str]:
    """What this run changed in Langfuse, so an edit to the suite shows up before its scores do."""
    lines: list[str] = []
    if changes.prompt_version is not None:
        lines.append(f"the prompt changed, so it is now version {changes.prompt_version}")
    for ids, what in (
        (changes.added, "added"),
        (changes.changed, "changed"),
        (changes.restored, "restored"),
        (changes.archived, "archived"),
    ):
        if ids:
            lines.append(f"{plural(len(ids), 'case')} {what}: {', '.join(ids)}")
    return lines
