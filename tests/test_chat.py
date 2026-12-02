import io

import pytest
from rich.console import Console

from llm_bonsai import report
from llm_bonsai.commands.chat import Command, parse, split_typed, stats, streamed_markdown
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.chat import Conversation, Reply, default_model
from llm_bonsai.core.teams import default_as, key_holder, planned, without_budget
from llm_bonsai.errors import LabError


def test_each_turn_sends_the_system_prompt_the_history_and_the_new_message() -> None:
    conversation = Conversation(system="Be brief.")
    conversation.record("hi", "hello")
    assert conversation.messages("and now?") == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "and now?"},
    ]


def test_no_system_prompt_means_no_system_message() -> None:
    assert Conversation().messages("hi") == [{"role": "user", "content": "hi"}]


def test_stats_show_what_was_measured() -> None:
    assert stats(Reply("x", 2.04, 0.31, 12, interrupted=False)) == "2.0s · first token 0.31s · 12 tokens"
    assert stats(Reply("", 0.5, None, None, interrupted=True)) == "0.5s · stopped"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("/exit", Command.EXIT), (" /Quit ", Command.EXIT), ("/q", Command.EXIT), ("exit", Command.EXIT),
        ("QUIT", Command.EXIT), ("/reset", Command.RESET), ("/clear", Command.RESET), ("/help", Command.HELP),
        ("/exti", Command.UNKNOWN), ("/", Command.UNKNOWN),
        ("  hello there ", "hello there"), ("exit the building, how?", "exit the building, how?"), ("", ""),
    ],
)  # fmt: skip
def test_parse_never_sends_a_slash_command_to_the_model(line: str, expected: Command | str) -> None:
    assert parse(line) == expected


def test_typing_during_a_reply_becomes_lines_and_a_partial_line() -> None:
    assert split_typed("", "/exit\r") == (["/exit"], "")
    assert split_typed("", "what about\x7f\x7f\x7f\x7f\x7fwho") == ([], "what who")
    assert split_typed("hel", "lo\nnext") == (["hello"], "next")
    assert split_typed("", "ab\x1b[Dc\x1bOH\x1b[1;5C") == ([], "abc")  # arrow, Home, Ctrl-arrow dropped


CONFIG = LabConfig.model_validate(
    {
        "models": [
            {"name": "vectors", "ollama": "all-minilm", "kind": "embed"},
            {"name": "small", "ollama": "qwen2.5:0.5b", "kind": "chat"},
            {"name": "large", "ollama": "qwen2.5:3b", "kind": "chat"},
        ],
        "teams": [
            {"alias": "search", "models": ["vectors", "large"], "members": [{"name": "alice", "models": ["vectors"]}]}
        ],
    }
)


def test_as_names_a_team_or_one_of_its_members() -> None:
    teams = planned(CONFIG)
    assert key_holder(teams, "support-bot").env_var == "LITELLM_KEY_SUPPORT_BOT"
    assert key_holder(teams, "search/alice").env_var == "LITELLM_KEY_SEARCH_ALICE"
    with pytest.raises(LabError, match="no team 'serch'; the platform has payments-ai, support-bot, search"):
        key_holder(teams, "serch")
    with pytest.raises(LabError, match=r"no member 'bob' in the lab config \(its members: search/alice\)"):
        key_holder(teams, "search/bob")
    with pytest.raises(LabError, match="no member ''"):
        key_holder(teams, "search/")


def test_the_default_model_is_the_first_chat_group_the_key_may_use() -> None:
    teams = planned(CONFIG)
    assert default_model(key_holder(teams, "payments-ai"), "payments-ai", CONFIG) == "small"  # the default chat group
    assert default_model(key_holder(teams, "search"), "search", CONFIG) == "large"
    with pytest.raises(LabError, match="search/alice's key may use no chat model group, only vectors"):
        default_model(key_holder(teams, "search/alice"), "search/alice", CONFIG)


def test_a_key_that_may_use_a_providers_group_still_defaults_to_an_ollama_one() -> None:
    config = LabConfig.model_validate(
        {
            "models": [
                {"name": "cloud", "provider": "zai", "model": "glm-5.3-flash", "key": "ZAI_API_KEY", "kind": "chat"},
                {"name": "small", "ollama": "qwen2.5:1.5b", "kind": "chat"},
                {"name": "vectors", "ollama": "all-minilm", "kind": "embed"},
            ],
            "teams": [
                {"alias": "both", "models": ["cloud", "small"]},
                {"alias": "cloud-only", "models": ["cloud"], "max_budget": 1},
            ],
        }
    )
    teams = planned(config)
    assert config.default_chat == "small"  # what the probes and the judge use
    assert default_model(key_holder(teams, "both"), "both", config) == "small"
    assert default_model(key_holder(teams, "cloud-only"), "cloud-only", config) == "cloud"
    assert without_budget(config) == ["both"]


def test_an_answer_keeps_html_as_text_and_prints_once_when_it_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.StringIO()
    monkeypatch.setattr(report, "console", Console(file=out, width=60, markup=False))
    with streamed_markdown() as show:
        for chunk in ("# Types\n\n", "Use `Vec<T>` or <Vec<T>> ", "for **lists**."):
            show(chunk)
    printed = out.getvalue()
    assert printed.count("Types") == 1  # not once per redraw
    assert "Vec<T>" in printed and "<Vec<T>>" in printed and "**" not in printed


def test_without_as_the_key_is_the_lab_configs_first_member_and_support_bot_only_without_one() -> None:
    def config(*teams: dict[str, object]) -> LabConfig:
        return LabConfig.model_validate({"teams": list(teams)})

    assert default_as(config()) == "support-bot"
    assert default_as(config({"alias": "ops", "models": ["chat-small"]})) == "ops"
    lab: dict[str, object] = {"alias": "lab", "models": ["chat-small"], "members": [{"name": "jane"}, {"name": "bob"}]}
    assert default_as(config({"alias": "ops", "models": ["chat-small"]}, lab)) == "lab/jane"
