"""`llm-bonsai chat`: talk to a model through the gateway, the way any client would.

Every turn is an ordinary gateway request with a team's or member's key (support-bot's unless
`--as` names another): it counts against their rate limit and budget, and LiteLLM traces it to
Langfuse. The whole conversation is one Langfuse session, so its turns read in order under Sessions.
"""

import os
import re
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum

import openai
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionUserMessageParam,
)
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.clients.langfuse import run_id
from llm_bonsai.commands.setup.teams import planned
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.errors import LabError
from llm_bonsai.lab import Lab
from llm_bonsai.models.lab import Member, Team

# POSIX only. On Windows the chat still works; it just echoes keys typed during a reply.
if sys.platform != "win32":
    import readline  # also gives the prompt line editing and history
    import termios


class Command(Enum):
    EXIT = "exit"
    RESET = "reset"
    HELP = "help"
    UNKNOWN = "unknown"


ALIASES = {
    "/exit": Command.EXIT, "/quit": Command.EXIT, "/q": Command.EXIT, "exit": Command.EXIT, "quit": Command.EXIT,
    "/reset": Command.RESET, "/clear": Command.RESET,
    "/help": Command.HELP, "/?": Command.HELP,
}  # fmt: skip
HELP = [
    ("/reset, /clear", "forget the conversation so far"),
    ("/exit, /quit", "leave (Ctrl-D works too)"),
    ("/help", "this list"),
    ("Ctrl-C", "stop a reply that is still streaming"),
]


def parse(line: str) -> Command | str:
    """A command, or the message to send. Anything starting with "/" is a command, never a message."""
    text = line.strip()
    command = ALIASES.get(text.lower())
    if command is not None:
        return command
    return Command.UNKNOWN if text.startswith("/") else text


def split_typed(partial: str, typed: str) -> tuple[list[str], str]:
    """What was typed while a reply streamed: the finished lines, and what's left on the current one.

    The terminal doesn't edit the line while it's in raw mode, so backspaces are applied here, and
    escape sequences (arrow keys, Home, End) are dropped whole.
    """
    lines: list[str] = []
    current = list(partial)
    typed = re.sub(r"\x1b(\[[0-9;]*[ -/]*[@-~]|O.|.)?", "", typed)
    for char in typed:
        if char in "\x7f\b":
            if current:
                current.pop()
        elif char in "\r\n":
            lines.append("".join(current))
            current = []
        elif char.isprintable():
            current.append(char)
    return lines, "".join(current)


class Keyboard:
    """Reads the user's lines. While a reply streams, keys aren't echoed, so they can't land in the
    middle of the reply; what was typed comes back at the next prompt instead."""

    def __init__(self) -> None:
        self._fd = sys.stdin.fileno() if sys.platform != "win32" and sys.stdin.isatty() else None
        self._lines: list[str] = []
        self._partial = ""

    @contextmanager
    def quiet(self) -> Generator[None]:
        fd = self._fd
        if sys.platform == "win32" or fd is None:
            yield
            return
        saved = termios.tcgetattr(fd)
        raw = termios.tcgetattr(fd)
        raw[3] &= ~(termios.ECHO | termios.ICANON)  # no echo, and keys readable before Enter
        raw[6][termios.VMIN] = 0
        raw[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, raw)
        try:
            yield
        finally:
            typed = b"".join(iter(lambda: os.read(fd, 1024), b"")).decode(errors="replace")
            termios.tcsetattr(fd, termios.TCSANOW, saved)
            lines, self._partial = split_typed(self._partial, typed)
            self._lines += lines

    def read(self, prompt: Text) -> str:
        if self._lines:
            line = self._lines.pop(0)
            report.console.print(prompt, line, sep="")
            return line
        prefill, self._partial = self._partial, ""
        if sys.platform == "win32":
            return report.console.input(prompt)
        if prefill:
            readline.set_startup_hook(lambda: readline.insert_text(prefill))
        try:
            return report.console.input(prompt)
        finally:
            readline.set_startup_hook(None)


@dataclass
class Conversation:
    system: str | None = None
    turns: list[ChatCompletionMessageParam] = field(default_factory=list[ChatCompletionMessageParam])

    def messages(self, user_text: str) -> list[ChatCompletionMessageParam]:
        """What the model sees for a new user message: the system prompt, the turns so far, then it."""
        system: list[ChatCompletionMessageParam] = [{"role": "system", "content": self.system}] if self.system else []
        return [*system, *self.turns, {"role": "user", "content": user_text}]

    def record(self, user_text: str, reply: str) -> None:
        asked: ChatCompletionUserMessageParam = {"role": "user", "content": user_text}
        answered: ChatCompletionAssistantMessageParam = {"role": "assistant", "content": reply}
        self.turns += [asked, answered]


@dataclass(frozen=True)
class Reply:
    text: str
    seconds: float
    ttft: float | None  # time to the first streamed token
    tokens: int | None  # completion tokens, as the gateway counted them
    interrupted: bool


def stream_reply(
    client: openai.OpenAI,
    model: str,
    messages: list[ChatCompletionMessageParam],
    user: str,
    session: str,
    on_text: Callable[[str], None],
) -> Reply:
    """Stream one answer, handing each piece of text to `on_text`; Ctrl-C stops it early.

    `user` is who's chatting: the gateway's end user and Langfuse's user id.
    """
    start = time.perf_counter()
    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True,
        stream_options={"include_usage": True},
        user=user,
        extra_body={"metadata": {"session_id": session, "tags": ["chat"]}},
    )
    parts: list[str] = []
    ttft = tokens = None
    interrupted = False
    try:
        for chunk in stream:
            if chunk.usage:
                tokens = chunk.usage.completion_tokens
            text = chunk.choices[0].delta.content if chunk.choices else None
            if text:
                ttft = ttft if ttft is not None else time.perf_counter() - start
                parts.append(text)
                on_text(text)
    except KeyboardInterrupt:
        stream.close()
        interrupted = True
    return Reply("".join(parts), time.perf_counter() - start, ttft, tokens, interrupted)


def stats(reply: Reply) -> str:
    details = [f"{reply.seconds:.1f}s"]
    if reply.ttft is not None:
        details.append(f"first token {reply.ttft:.2f}s")
    if reply.tokens is not None:
        details.append(f"{reply.tokens} tokens")
    if reply.interrupted:
        details.append("stopped")
    return " · ".join(details)


def key_holder(teams: Sequence[Team], name: str) -> Team | Member:
    """The team or member `--as` names: a team alias, or team/member."""
    alias, slash, member = name.partition("/")
    team = next((team for team in teams if team.alias == alias), None)
    if team is None:
        raise LabError(f"no team {alias!r}; the lab has {', '.join(team.alias for team in teams)}")
    if not slash:
        return team
    found = next((m for m in team.members if m.user_id == name), None)
    if found is None:
        members = ", ".join(m.user_id for m in team.members) or "none"
        raise LabError(f"team {alias} has no member {member!r} in the lab config (its members: {members})")
    return found


def default_model(holder: Team | Member, as_: str, config: LabConfig) -> str:
    """The first chat model group the key may use: the default one, for the probe teams."""
    chat_groups = {group.name for group in config.models if group.kind == "chat"}
    found = next((model for model in holder.models if model in chat_groups), None)
    if found is None:
        raise LabError(
            f"{as_}'s key may use no chat model group, only {', '.join(holder.models)}; "
            f"add one to its models in {config.path or 'bonsai.toml'}"
        )
    return found


def run(lab: Lab, model: str | None, system: str | None, as_: str) -> None:
    holder = key_holder(planned(lab.config), as_)
    model = model or default_model(holder, as_, lab.config)
    lab.gateway.require()
    client = lab.gateway.client(lab.env.get(holder.env_var), timeout_s=120)
    conversation = Conversation(system)
    keyboard = Keyboard()
    session = run_id("chat")
    report.pairs(
        ("Model", f"{model}, through the gateway as {as_}"),
        ("Session", f"{lab.langfuse.session_url(session)} (`llm-bonsai ui` first)"),
        ("Commands", "/reset, /exit, /help"),
        label_style="bold cyan",
    )
    while True:
        try:
            entered = parse(keyboard.read(Text("\nyou ", style="bold green")))
        except (EOFError, KeyboardInterrupt):
            entered = Command.EXIT
        if entered is Command.EXIT:
            report.note("\nbye")
            return
        if entered is Command.HELP:
            report.pairs(*HELP)
            continue
        if entered is Command.RESET:
            conversation.turns.clear()
            report.note("conversation cleared: the model starts from scratch")
            continue
        if entered is Command.UNKNOWN:
            report.note("unknown command; /help lists them (nothing was sent)")
            continue
        if not entered:
            continue

        report.console.print(Text("model ", style="bold magenta"), end="")
        try:
            with keyboard.quiet():
                reply = stream_reply(
                    client, model, conversation.messages(entered), as_, session,
                    lambda text: report.console.print(text, end="", soft_wrap=True),
                )  # fmt: skip
        except openai.APIStatusError as error:
            report.line(report.http(error.status_code), f" {error.message}")
            continue
        except openai.APIConnectionError as error:
            report.line(("the gateway didn't answer: ", "red"), str(error))
            continue
        report.console.print()
        report.note(stats(reply))
        if reply.text:
            conversation.record(entered, reply.text)
