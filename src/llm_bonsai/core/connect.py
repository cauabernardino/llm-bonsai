"""Connect your own tools to the gateway: Claude Code, any tool on Anthropic's or OpenAI's API, or a script.

`connect` gives each tool and holder a key of its own, so `usage` shows which tool spent what, and revoking one
tool's key leaves the others working. The tool reads the gateway's URL, the key and the model group from
environment variables, which `connect` prints as `export` lines.
"""

import shlex
from dataclasses import dataclass
from pathlib import Path

import certifi

from llm_bonsai.catalog import INGRESS_NAMESPACE, Tool, tool_key_alias, tool_key_var
from llm_bonsai.clients.credentials import Credentials, Secrets
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.chat import default_model
from llm_bonsai.core.install.ingress import CA_CERTIFICATE, CA_FILE
from llm_bonsai.core.teams import ensure_key
from llm_bonsai.errors import LabError
from llm_bonsai.models.lab import Member, Team

# The platform's CA after the public ones, for clients whose CA setting replaces their trust store rather than adding
# to it (SSL_CERT_FILE): the platform's CA alone would break every other HTTPS call made with the same variables.
CA_BUNDLE = "ca-bundle.pem"
# Claude Code's model settings: the one it starts on, what its model aliases resolve to (`haiku` also runs its
# background tasks), and its subagents'. All of them name the same model group, since a model the key may not use
# would be refused.
CLAUDE_CODE_MODELS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


@dataclass(frozen=True)
class Trust:
    """The files a client needs to trust the platform's CA, with network exposure."""

    ca: Path  # the platform's CA alone, for settings that add to the trust store
    bundle: Path  # the public CAs plus the platform's


@dataclass(frozen=True)
class Connection:
    tool: Tool
    gateway_url: str
    key: str
    model: str
    local: bool  # whether Ollama serves the model group
    trust: Trust | None  # None with local exposure: plain HTTP on localhost

    def variables(self) -> dict[str, str]:
        """The variables the tool reads, plus the CA ones with network exposure: Node adds NODE_EXTRA_CA_CERTS to its
        CAs, while Python, OpenSSL and Rust clients take SSL_CERT_FILE, and `requests` REQUESTS_CA_BUNDLE, instead of
        theirs. Each tool gets all three: which runtime a tool is built on isn't known here."""
        anthropic = {"ANTHROPIC_BASE_URL": self.gateway_url, "ANTHROPIC_API_KEY": self.key}  # sent as x-api-key
        openai = {
            "OPENAI_BASE_URL": f"{self.gateway_url}/v1",
            "OPENAI_API_BASE": f"{self.gateway_url}/v1",  # what clients from before openai 1.0 read
            "OPENAI_API_KEY": self.key,
        }
        trust = (
            {}
            if self.trust is None
            else {
                "NODE_EXTRA_CA_CERTS": str(self.trust.ca),
                "SSL_CERT_FILE": str(self.trust.bundle),
                "REQUESTS_CA_BUNDLE": str(self.trust.bundle),
            }
        )
        if self.tool is Tool.claude_code:
            return {**self.claude_code(), **trust}
        if self.tool is Tool.anthropic:
            return {**anthropic, **trust}
        if self.tool is Tool.openai:
            return {**openai, **trust}
        return {**anthropic, **openai, **trust}

    def claude_code(self) -> dict[str, str]:
        found = {
            "ANTHROPIC_BASE_URL": self.gateway_url,
            # A Bearer token: Claude Code prefers it to a claude.ai login, and, unlike ANTHROPIC_API_KEY, doesn't ask
            # whether to use it.
            "ANTHROPIC_AUTH_TOKEN": self.key,
            **dict.fromkeys(CLAUDE_CODE_MODELS, self.model),
        }
        if self.local:
            # Claude Code asks for extended thinking, which LiteLLM hands on to Ollama, and Ollama refuses it for a
            # model that can't think (measured with qwen2.5:1.5b: HTTP 400 "does not support thinking").
            found["CLAUDE_CODE_DISABLE_THINKING"] = "1"
        return found

    def cleared(self) -> list[str]:
        """The Anthropic credential the tool doesn't use, which an earlier `connect` in the same shell may have set:
        the Anthropic SDK would send both, and Claude Code asks about an ANTHROPIC_API_KEY."""
        if self.tool is Tool.claude_code:
            return ["ANTHROPIC_API_KEY"]
        return ["ANTHROPIC_AUTH_TOKEN"] if self.tool in (Tool.anthropic, Tool.env) else []

    def exports(self) -> str:
        unsets = "".join(f"unset {name}\n" for name in self.cleared())
        return unsets + "".join(f"export {name}={shlex.quote(value)}\n" for name, value in self.variables().items())


def is_local(model: str, config: LabConfig) -> bool:
    return any(group.name == model and group.local for group in config.models)


def model_for(holder: Team | Member, as_: str, model: str | None, config: LabConfig) -> str:
    """`model`, checked against the chat model groups the key may use, or the first of them (an Ollama one if any)."""
    if model is None:
        return default_model(holder, as_, config)
    if model not in holder.models:
        raise LabError(f"{as_}'s key may not use {model!r}, only {', '.join(holder.models)}")
    if model not in config.chat_groups:
        raise LabError(f"{model} isn't a chat model group; {as_} may chat with {chat_groups(holder, config)}")
    return model


def chat_groups(holder: Team | Member, config: LabConfig) -> str:
    return ", ".join(group for group in holder.models if group in config.chat_groups) or "none"


def agent_warning(tool: Tool, model: str, holder: Team | Member, config: LabConfig) -> str | None:
    """A warning when Claude Code would run on Ollama: its prompts (10,509 tokens for "What is 2+2?") outgrow Ollama's
    context window, which cuts them, so the model misses its instructions and tools."""
    if tool is not Tool.claude_code or not is_local(model, config):
        return None
    paid = [group for group in holder.models if group in config.chat_groups and not is_local(group, config)]
    instead = f"--model {paid[0]}" if paid else "a provider's model group with a max_budget (docs/connect.md)"
    return (
        f"{model} is served by Ollama, which cuts Claude Code's long prompts to fit its context window: the model "
        f"misses most of its instructions and tools. Try {instead}"
    )


def ensure_tool_key(
    admin: GatewayAdmin, credentials: Credentials, holder: Team | Member, as_: str, tool: Tool
) -> tuple[str, bool]:
    """The tool's key, made on first use in the holder's team, with the holder's models and limits; and whether it
    is new. An existing one gets them again, as `setup teams` gives them too."""
    team_alias = as_.partition("/")[0]
    team = admin.find_team(team_alias)
    user_id = holder.user_id if isinstance(holder, Member) else None
    if team is None or (user_id is not None and user_id not in team.member_ids):
        raise LabError(f"the gateway has no {as_} yet; run `llm-bonsai setup teams`")
    alias = tool_key_alias(as_, tool)
    limits = holder.key_limits()
    return ensure_key(
        admin,
        credentials,
        tool_key_var(as_, tool),
        alias,
        limits,
        lambda: admin.generate_key(team.team_id, alias, user_id, **limits),
    )


def revoke(admin: GatewayAdmin, credentials: Credentials, as_: str, tool: Tool) -> bool:
    """Delete the tool's key and its credential; whether there was one."""
    env_var = tool_key_var(as_, tool)
    held = credentials.find(env_var) is not None
    admin.delete_key_alias(tool_key_alias(as_, tool))
    credentials.remove(env_var)
    return held


def save_trust(kube: Secrets, home: Path) -> Trust:
    """The platform's CA, from the cluster (so a CA reissued for a new domain is the one trusted), and the bundle."""
    found = kube.secret_data(INGRESS_NAMESPACE, CA_CERTIFICATE)
    if found is None:
        raise LabError("the platform has no CA yet; run `llm-bonsai setup ingress` on the lab host")
    ca_pem = found["tls.crt"]
    home.mkdir(parents=True, exist_ok=True)
    trust = Trust(home / CA_FILE, home / CA_BUNDLE)
    trust.ca.write_text(ca_pem)
    trust.bundle.write_text(Path(certifi.where()).read_text().rstrip("\n") + "\n" + ca_pem)
    return trust
