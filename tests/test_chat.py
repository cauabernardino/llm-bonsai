import io
import json
from collections.abc import Iterator

import httpx2  # openai's own HTTP client
import openai
import pytest
from rich.console import Console
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.commands.chat import (
    MARGIN,
    Command,
    parse,
    readline_prompt,
    rows_taken,
    say,
    split_typed,
    stats,
    streamed_markdown,
    your_message,
)
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.chat import Chat, Conversation, Reply, default_model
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


def test_readline_gets_the_prompt_with_its_colour_codes_marked_as_taking_no_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terminal = Console(file=io.StringIO(), force_terminal=True, color_system="standard")
    monkeypatch.setattr(report, "console", terminal)
    assert readline_prompt(Text("you ", style="bold green")) == "\x01\x1b[1;32m\x02you \x01\x1b[0m\x02"

    monkeypatch.setattr(report, "console", Console(file=io.StringIO(), force_terminal=False))
    assert readline_prompt(Text("you ", style="bold green")) == "you "  # piped: nothing to mark


def test_your_message_sits_on_the_right_inside_the_margin_and_wraps_at_two_thirds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = io.StringIO()
    width = 40
    monkeypatch.setattr(report, "console", Console(file=out, width=width))
    say(your_message("hi"))
    say(your_message("a message long enough to wrap well before the left edge"))
    rows = [row.rstrip() for row in out.getvalue().splitlines()]
    edge = width - MARGIN
    assert rows[:2] == ["you".rjust(edge), "hi".rjust(edge)]
    assert all(len(row) == edge for row in rows)  # flush right, inside the margin
    assert max(len(row.strip()) for row in rows[2:]) == (width - 2 * MARGIN) * 2 // 3


@pytest.mark.parametrize(
    ("typed", "rows"),
    [
        ("› hi", 1),
        ("x" * 80, 1),
        ("x" * 81, 2),
        ("› a" + "語" * 78 + "b", 3),
    ],  # the last: 160 cells, a wide character pushed past the edge
)
def test_the_rows_a_typed_line_took_follow_the_terminals_wrapping(typed: str, rows: int) -> None:
    assert rows_taken(typed, 80) == rows


def test_an_answer_taller_than_the_terminal_is_printed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.StringIO()
    monkeypatch.setattr(report, "console", Console(file=out, width=40, height=5, force_terminal=True, markup=False))
    with streamed_markdown() as show:
        for i in range(20):
            show(f"line {i}\n\n")
    assert out.getvalue().count("line 19") == 1


def test_what_arrived_before_a_reply_failed_is_still_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.StringIO()
    monkeypatch.setattr(report, "console", Console(file=out, width=60, markup=False))
    with pytest.raises(RuntimeError), streamed_markdown() as show:
        show("half an answer")
        raise RuntimeError
    assert out.getvalue().count("half an answer") == 1


def chat_answering(handler: httpx2.MockTransport) -> Chat:
    client = openai.OpenAI(
        base_url="http://gateway/v1", api_key="k", max_retries=0, http_client=httpx2.Client(transport=handler)
    )
    return Chat(client, "chat-small", "lab/jane", "session")


def test_ctrl_c_before_the_first_token_stops_the_reply_not_the_chat() -> None:
    def interrupted(request: httpx2.Request) -> httpx2.Response:
        raise KeyboardInterrupt

    reply = chat_answering(httpx2.MockTransport(interrupted)).reply([{"role": "user", "content": "hi"}], print)
    assert reply.interrupted and reply.text == ""


class Events(httpx2.SyncByteStream):
    """A streamed response body that remembers whether the client closed it."""

    def __init__(self, *events: object) -> None:
        self.events = events
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for event in self.events:
            yield f"data: {json.dumps(event)}\n\n".encode()

    def close(self) -> None:
        self.closed = True


def streaming(events: Events) -> httpx2.MockTransport:
    return httpx2.MockTransport(
        lambda request: httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=events)
    )


TOKEN = {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "chat-small",
         "choices": [{"index": 0, "delta": {"content": "Hel"}, "finish_reason": None}]}  # fmt: skip


def test_an_error_in_the_middle_of_the_stream_closes_it_after_showing_the_text_so_far() -> None:
    events = Events(TOKEN, {"error": {"message": "Ollama went away"}})
    shown: list[str] = []
    with pytest.raises(openai.APIError, match="Ollama went away"):
        chat_answering(streaming(events)).reply([{"role": "user", "content": "hi"}], shown.append)
    assert shown == ["Hel"] and events.closed


def test_ctrl_c_in_the_middle_of_the_stream_closes_it_and_keeps_the_text_so_far() -> None:
    def interrupt(text: str) -> None:
        raise KeyboardInterrupt

    events = Events(TOKEN, TOKEN)
    reply = chat_answering(streaming(events)).reply([{"role": "user", "content": "hi"}], interrupt)
    assert reply.interrupted and reply.text == "Hel" and events.closed
