"""Chat with a model through the gateway, the way any client would.

Every turn is an ordinary gateway request with a team's or member's key: it counts against their
rate limit and budget, and LiteLLM traces it to Langfuse. The whole conversation is one Langfuse
session, so its turns read in order under Sessions.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import openai
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionMessageParam,
    ChatCompletionUserMessageParam,
)

from llm_bonsai.clients.lab import Lab
from llm_bonsai.clients.langfuse import run_id
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.errors import LabError
from llm_bonsai.core.teams import planned
from llm_bonsai.models.lab import Member, Team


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


@dataclass(frozen=True)
class Chat:
    """A conversation's connection: a team's or member's key, the model group, and the Langfuse session."""

    client: openai.OpenAI
    model: str
    user: str  # who's chatting, the key holder's name: the gateway's end user and Langfuse's user id
    session: str

    def reply(self, messages: list[ChatCompletionMessageParam], on_text: Callable[[str], None]) -> Reply:
        """Stream one answer, handing each piece of text to `on_text`; Ctrl-C stops it early."""
        start = time.perf_counter()
        stream = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            stream=True,
            stream_options={"include_usage": True},
            user=self.user,
            extra_body={"metadata": {"session_id": self.session, "tags": ["chat"]}},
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


def key_holder(teams: Sequence[Team], name: str) -> Team | Member:
    """The team or member a name picks: a team alias, or team/member."""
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


def open_chat(lab: Lab, model: str | None, as_: str) -> Chat:
    """A chat with the key of `as_`, a team or team/member, on `model` or the first chat model group its key may use."""
    holder = key_holder(planned(lab.config), as_)
    model = model or default_model(holder, as_, lab.config)
    lab.gateway.require()
    return Chat(lab.gateway.client(lab.env.get(holder.env_var), timeout_s=120), model, as_, run_id("chat"))
