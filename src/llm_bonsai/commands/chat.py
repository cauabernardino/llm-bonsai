"""`llm-bonsai chat`: an interactive conversation with a model through the gateway.

The keyboard handling lives here; the conversation and the gateway call are `core.chat`'s.
"""

import os
import re
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import Enum
from typing import Annotated

import openai
import typer
from markdown_it import MarkdownIt
from rich.align import Align
from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.control import Control
from rich.live import Live
from rich.markdown import Markdown
from rich.padding import Padding
from rich.segment import ControlType
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.commands.context import lab_of
from llm_bonsai.core.chat import Conversation, Reply, open_chat
from llm_bonsai.core.teams import default_as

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
    """Reads the user's lines, and takes the typing off the screen so the chat shows each message its own way.
    While a reply streams, keys aren't echoed, so they can't land in the middle of the reply; what was typed
    comes back at the next prompt instead."""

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
            if (
                sys.platform != "win32"
                and line
                and line != readline.get_history_item(readline.get_current_history_length())
            ):
                readline.add_history(line)  # as readline does for a line typed at the prompt
            return line
        prefill, self._partial = self._partial, ""
        if sys.platform == "win32" or self._fd is None:  # no readline in play
            line = report.console.input(prompt)
            if not sys.stdin.isatty():
                report.console.print()  # the line wasn't echoed, nor its Enter
                return line
        else:
            if prefill:
                readline.set_startup_hook(lambda: readline.insert_text(prefill))
            try:
                line = input(readline_prompt(prompt))
            finally:
                readline.set_startup_hook(None)
        if sys.stdout.isatty() and report.console.is_terminal:
            width = report.console.width + report.console.legacy_windows  # which reports a column short
            rows = rows_taken(prompt.plain + line, width)
            report.console.control(*[Control.move_to_column(0, -1), Control((ControlType.ERASE_IN_LINE, 2))] * rows)
        return line


def rows_taken(typed: str, width: int) -> int:
    """The rows a line typed at the prompt took: the terminal wraps it at its width, moving a wide character
    that doesn't fit whole to the next row; Enter then moves below the last one."""
    rows, used = 1, 0
    for char in typed:
        cells = cell_len(char)
        if used + cells > width:
            rows, used = rows + 1, 0
        used += cells
    return rows


def readline_prompt(prompt: Text) -> str:
    """The prompt as readline must get it, its colour codes marked as taking no width.

    rich's `Console.input` prints the prompt itself and gives readline an empty one, so readline
    believes the line starts at column 0 and erases the prompt when the cursor returns there."""
    with report.console.capture() as captured:
        report.console.print(prompt, end="")
    return re.sub(r"(\x1b\[[0-9;]*m)", "\001\\1\002", captured.get())


MARGIN = 1  # columns kept clear on each side of the conversation


def say(renderable: RenderableType, style: str = "") -> None:
    """Print a part of the conversation inside its margins."""
    report.console.print(Padding(renderable, (0, MARGIN)), style=style)


def your_message(message: str) -> RenderableType:
    """A message the user sent, on the right as a chat app shows it, wrapping at two thirds of the width."""
    you = Text("you", style="bold green", justify="right")
    width = min(max(cell_len(message), you.cell_len), (report.console.width - 2 * MARGIN) * 2 // 3)
    return Align.right(Group(you, Text(message, justify="right")), width=width)


def stats(reply: Reply) -> str:
    details = [f"{reply.seconds:.1f}s"]
    if reply.ttft is not None:
        details.append(f"first token {reply.ttft:.2f}s")
    if reply.tokens is not None:
        details.append(f"{reply.tokens} tokens")
    if reply.interrupted:
        details.append("stopped")
    return " · ".join(details)


class Answer(Markdown):
    """A model's answer as Markdown, with HTML kept as text: rich drops HTML tags, and an answer about `Vec<T>`
    or `<div>` must show them."""

    def __init__(self, markup: str) -> None:
        super().__init__(markup)
        self.parsed = MarkdownIt("commonmark", {"html": False}).enable(["strikethrough", "table"]).parse(markup)


@contextmanager
def streamed_markdown() -> Generator[Callable[[str], None]]:
    """Show the answer as Markdown while it streams in, then print it once, whole.

    While streaming, an answer taller than the terminal is cut at its bottom: a redraw can't reach lines that
    scrolled away, so it would leave copies of them behind. `Live.stop()` redraws with no height limit, so the
    last frame is empty and the answer is printed once, after it, even if the reply fails."""
    parts: list[str] = []
    streaming = True

    def frame() -> RenderableType:
        return Padding(Answer("".join(parts)), (0, MARGIN)) if streaming else Text("")

    try:
        with Live(console=report.console, get_renderable=frame, refresh_per_second=10, transient=True):
            try:
                yield parts.append
            finally:
                streaming = False
    finally:
        if parts:
            say(Answer("".join(parts)))


def command(
    ctx: typer.Context,
    model: Annotated[
        str | None,
        typer.Option(help="Gateway model group to talk to (default: the first chat model group the key may use)."),
    ] = None,
    system: Annotated[str | None, typer.Option(help="A system prompt for the whole conversation.")] = None,
    as_: Annotated[
        str | None,
        typer.Option(
            "--as",
            metavar="TEAM[/MEMBER]",
            help="Whose key to chat with: a team, or one of its members (default: the lab config's first member).",
        ),
    ] = None,
) -> None:
    """Chat with a model through the gateway, streamed; the conversation is one Langfuse session."""
    lab = lab_of(ctx)
    as_ = as_ or default_as(lab.config)
    chat = open_chat(lab, model, as_)
    conversation = Conversation(system)
    keyboard = Keyboard()
    report.pairs(
        ("Model", f"{chat.model}, through the gateway as {as_}"),
        ("Session", f"{lab.langfuse.session_url(chat.session)} (`llm-bonsai ui` first)"),
        ("Commands", "/reset, /exit, /help"),
        label_style="bold cyan",
    )
    while True:
        try:
            report.console.print()
            line = keyboard.read(Text(" " * MARGIN + "› ", style="bold green")).strip()
            entered = parse(line)
            if isinstance(entered, str) and entered:
                say(your_message(entered))
            elif line:
                say(line, style="dim")  # a command: shown, but not as a message
        except (EOFError, KeyboardInterrupt):
            entered = Command.EXIT
        if entered is Command.EXIT:
            report.console.print()
            say("bye", style="dim")
            return
        if entered is Command.HELP:
            say(report.aligned(*HELP))
            continue
        if entered is Command.RESET:
            conversation.turns.clear()
            say("conversation cleared: the model starts from scratch", style="dim")
            continue
        if entered is Command.UNKNOWN:
            say("unknown command; /help lists them (nothing was sent)", style="dim")
            continue
        if not entered:
            continue

        report.console.print()
        say(Text(chat.model, style="bold magenta"))
        try:
            with keyboard.quiet(), streamed_markdown() as show:
                reply = chat.reply(conversation.messages(entered), show)
        except openai.APIStatusError as error:
            say(Text.assemble(report.http(error.status_code), f" {error.message}"))
            continue
        except openai.APIConnectionError as error:  # also a connection dropped mid-reply
            say(Text.assemble(("the gateway stopped answering: ", "red"), str(error)))
            continue
        except openai.APIError as error:  # any other, e.g. an error event mid-stream
            say(Text.assemble(("the reply failed: ", "red"), error.message))
            continue
        say(stats(reply), style="dim")
        if reply.text:
            conversation.record(entered, reply.text)
