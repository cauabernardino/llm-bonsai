"""Chat with a model through the gateway, the way any client would.

Every turn is an ordinary gateway request with a team's or member's key: it counts against their
rate limit and budget, and LiteLLM traces it to Langfuse. The whole conversation is one Langfuse
session, so its turns read in order under Sessions.
"""

import time
from collections.abc import Callable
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
from llm_bonsai.core.teams import key_holder, planned
from llm_bonsai.errors import LabError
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
        """Stream one answer, handing each piece of text to `on_text`; Ctrl-C stops it early, even before
        the first token. The stream is closed however the reply ends."""
        start = time.perf_counter()
        parts: list[str] = []
        ttft = tokens = None
        interrupted = False
        try:
            with self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                stream=True,
                stream_options={"include_usage": True},
                user=self.user,
                extra_body={"metadata": {"session_id": self.session, "tags": ["chat"]}},
            ) as stream:
                for chunk in stream:
                    if chunk.usage:
                        tokens = chunk.usage.completion_tokens
                    text = chunk.choices[0].delta.content if chunk.choices else None
                    if text:
                        ttft = ttft if ttft is not None else time.perf_counter() - start
                        parts.append(text)
                        on_text(text)
        except KeyboardInterrupt:
            interrupted = True
        return Reply("".join(parts), time.perf_counter() - start, ttft, tokens, interrupted)


def default_model(holder: Team | Member, as_: str, config: LabConfig) -> str:
    """The first chat model group the key may use, an Ollama one if it may use any: a provider's costs money,
    so it's used only when it's all the key has, or when named with --model."""
    local = {group.name for group in config.models if group.local}
    usable = [model for model in holder.models if model in config.chat_groups]
    found = next((model for model in usable if model in local), next(iter(usable), None))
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
    return Chat(lab.gateway.client_as(holder.env_var, timeout_s=120), model, as_, run_id("chat"))
