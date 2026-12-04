"""`connect`: the variables each tool gets, the key it gets, and where that key shows up and goes."""

import subprocess
from pathlib import Path
from typing import Any

import certifi
import pytest
from fakes import FakeLiteLLM, FakeSecrets
from fakes import credentials as held

from llm_bonsai.catalog import Tool, tool_key_alias, tool_key_of, tool_key_var
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.connect import (
    CLAUDE_CODE_MODELS,
    Connection,
    Trust,
    agent_warning,
    ensure_tool_key,
    model_for,
    revoke,
    save_trust,
)
from llm_bonsai.core.install.ingress import CA_CERTIFICATE
from llm_bonsai.core.teams import ensure_teams, planned
from llm_bonsai.core.usage import alias_from_keys, key_label
from llm_bonsai.errors import LabError
from llm_bonsai.models.usage import KeyMetadata

GROUPS: list[dict[str, Any]] = [
    {"name": "chat-small", "ollama": "qwen2.5:1.5b", "kind": "chat"},
    {"name": "embed", "ollama": "nomic-embed-text", "kind": "embed"},
    {"name": "chat-glm", "provider": "zai", "model": "glm-5.3-flash", "key": "ZAI_API_KEY", "kind": "chat"},
]
LAB = LabConfig.model_validate(
    {
        "models": GROUPS,
        "teams": [
            {
                "alias": "lab",
                "models": ["chat-small", "embed", "chat-glm"],
                "max_budget": 5,
                "members": [{"name": "ana", "max_budget": 1}, {"name": "bo", "models": ["embed"]}],
            }
        ],
    }
)
TRUST = Trust(Path("/home/me/.config/llm-bonsai/ca.crt"), Path("/home/me/.config/llm-bonsai/ca-bundle.pem"))


def connection(tool: Tool, trust: Trust | None = None) -> Connection:
    return Connection(tool, "https://gateway.lab.example:8443", "sk-1", "chat-glm", False, trust)


def test_claude_code_gets_the_gateway_a_bearer_key_and_the_model_group_for_every_model_it_picks() -> None:
    variables = connection(Tool.claude_code).variables()
    assert variables["ANTHROPIC_BASE_URL"] == "https://gateway.lab.example:8443"
    assert variables["ANTHROPIC_AUTH_TOKEN"] == "sk-1"
    assert all(variables[name] == "chat-glm" for name in CLAUDE_CODE_MODELS)
    assert not any(name.startswith("OPENAI") for name in variables)
    assert "ANTHROPIC_API_KEY" not in variables  # Claude Code would ask whether to use it
    assert "CLAUDE_CODE_DISABLE_THINKING" not in variables


def test_claude_code_doesnt_ask_ollama_for_thinking() -> None:
    local = Connection(Tool.claude_code, "http://localhost:4000", "sk-1", "chat-small", True, None)
    assert local.variables()["CLAUDE_CODE_DISABLE_THINKING"] == "1"


def test_openai_tools_get_the_v1_url_under_both_names_clients_read() -> None:
    assert connection(Tool.openai).variables() == {
        "OPENAI_BASE_URL": "https://gateway.lab.example:8443/v1",
        "OPENAI_API_BASE": "https://gateway.lab.example:8443/v1",
        "OPENAI_API_KEY": "sk-1",
    }


def test_anthropic_tools_get_the_key_the_sdks_read() -> None:
    assert connection(Tool.anthropic).variables() == {
        "ANTHROPIC_BASE_URL": "https://gateway.lab.example:8443",
        "ANTHROPIC_API_KEY": "sk-1",
    }


@pytest.mark.parametrize("tool", list(Tool))
def test_with_network_exposure_node_adds_the_ca_and_the_rest_get_the_bundle_that_keeps_public_cas(tool: Tool) -> None:
    variables = connection(tool, TRUST).variables()
    assert variables["NODE_EXTRA_CA_CERTS"] == str(TRUST.ca)
    assert variables["SSL_CERT_FILE"] == variables["REQUESTS_CA_BUNDLE"] == str(TRUST.bundle)


def test_env_gets_both_apis_without_claude_codes_own() -> None:
    variables = connection(Tool.env).variables()
    assert {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} <= set(variables)
    assert "ANTHROPIC_AUTH_TOKEN" not in variables and not set(CLAUDE_CODE_MODELS) & set(variables)


@pytest.mark.parametrize(
    ("first", "then", "left"),
    [
        (Tool.claude_code, Tool.anthropic, "ANTHROPIC_AUTH_TOKEN"),
        (Tool.anthropic, Tool.claude_code, "ANTHROPIC_API_KEY"),
        (Tool.claude_code, Tool.env, "ANTHROPIC_AUTH_TOKEN"),
    ],
)
def test_a_later_connect_in_the_same_shell_clears_the_other_anthropic_credential(
    first: Tool, then: Tool, left: str
) -> None:
    script = connection(first).exports() + connection(then).exports() + f'printf %s "${{{left}-unset}}"'
    assert subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True).stdout == "unset"


def test_the_ca_is_saved_from_the_cluster_and_bundled_after_the_public_cas(tmp_path: Path) -> None:
    pem = "-----BEGIN CERTIFICATE-----\nlab\n-----END CERTIFICATE-----\n"
    trust = save_trust(FakeSecrets(**{CA_CERTIFICATE: {"tls.crt": pem}}), tmp_path / "home")
    assert trust.ca.read_text() == pem
    bundle = trust.bundle.read_text()
    assert bundle.startswith(Path(certifi.where()).read_text().rstrip("\n")) and bundle.endswith("\n" + pem)
    with pytest.raises(LabError, match="run `llm-bonsai apply`"):
        save_trust(FakeSecrets(), tmp_path)


def test_exports_survive_the_shell() -> None:
    odd = Connection(Tool.openai, "http://localhost:4000", "sk-it's $HOME", "chat-small", True, None)
    script = odd.exports() + 'printf %s "$OPENAI_API_KEY"'
    assert subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True).stdout == "sk-it's $HOME"
    assert all(line.startswith(("export ", "unset ")) for line in odd.exports().splitlines())


def test_a_tool_key_is_named_after_its_holder_and_tool_and_found_again_from_its_alias() -> None:
    assert tool_key_var("lab/ana", Tool.claude_code) == "LITELLM_KEY_LAB_ANA_CLAUDE_CODE"
    assert tool_key_var("lab", Tool.env) == "LITELLM_KEY_LAB_ENV"
    assert tool_key_alias("lab/ana", Tool.openai) == "connect/openai/lab/ana"
    assert tool_key_of("connect/openai/lab/ana") == ("lab/ana", "openai")
    assert tool_key_of("lab/ana-key") is None and tool_key_of("connect/openai") is None


def test_the_model_defaults_like_chat_and_must_be_a_chat_group_the_key_may_use() -> None:
    ana, bo = planned(LAB)[2].members
    assert model_for(ana, "lab/ana", None, LAB) == "chat-small"  # Ollama's first: it costs nothing
    assert model_for(ana, "lab/ana", "chat-glm", LAB) == "chat-glm"
    with pytest.raises(LabError, match="isn't a chat model group"):
        model_for(ana, "lab/ana", "embed", LAB)
    with pytest.raises(LabError, match="may not use 'chat-glm'"):
        model_for(bo, "lab/bo", "chat-glm", LAB)


def test_an_agent_on_a_local_model_is_warned_and_pointed_at_a_provider_group() -> None:
    lab = planned(LAB)[2]
    warning = agent_warning(Tool.claude_code, "chat-small", lab, LAB)
    assert warning is not None and "--model chat-glm" in warning
    assert agent_warning(Tool.claude_code, "chat-glm", lab, LAB) is None
    assert agent_warning(Tool.openai, "chat-small", lab, LAB) is None  # a script or SDK may be fine with it


def test_a_members_tool_key_is_theirs_in_the_team_with_their_limits_and_kept_on_rerun() -> None:
    fake, credentials = FakeLiteLLM({}), held()
    teams = planned(LAB)
    ensure_teams(fake.admin(), credentials, teams)
    ana = teams[2].members[0]
    fake.calls.clear()

    key, new = ensure_tool_key(fake.admin(), credentials, ana, "lab/ana", Tool.claude_code)

    generated = next(body for path, body in fake.calls if path == "/key/generate")
    assert generated == {
        "team_id": "id-lab",
        "user_id": "lab/ana",
        "key_alias": "connect/claude-code/lab/ana",
        **ana.key_limits(),
    }
    assert new and credentials.get("LITELLM_KEY_LAB_ANA_CLAUDE_CODE") == key
    assert credentials.get(ana.env_var) != key  # the member's own key stays as it was

    fake.valid_keys.add(key)
    assert ensure_tool_key(fake.admin(), credentials, ana, "lab/ana", Tool.claude_code) == (key, False)


def test_a_saved_key_with_another_alias_is_not_reused() -> None:
    fake, credentials = FakeLiteLLM({}), held()
    teams = planned(LAB)
    ensure_teams(fake.admin(), credentials, teams)
    ana_key = credentials.get("LITELLM_KEY_LAB_ANA")
    credentials.set("LITELLM_KEY_LAB_ANA_ENV", ana_key)  # say, left behind by a holder whose name maps onto it
    fake.valid_keys.add(ana_key)

    key, new = ensure_tool_key(fake.admin(), credentials, teams[2].members[0], "lab/ana", Tool.env)

    assert (
        new
        and key != ana_key
        and ("/key/update", {"key": ana_key, **teams[2].members[0].key_limits()}) not in (fake.calls)
    )


def test_setup_teams_gives_tool_keys_the_holders_current_models_and_limits() -> None:
    fake, credentials = FakeLiteLLM({}), held()
    ensure_teams(fake.admin(), credentials, planned(LAB))
    ana = planned(LAB)[2].members[0]
    key, _ = ensure_tool_key(fake.admin(), credentials, ana, "lab/ana", Tool.claude_code)
    fake.valid_keys.add(key)
    cheaper = LabConfig.model_validate(
        {"models": GROUPS, "teams": [{"alias": "lab", "models": ["chat-small"], "members": [{"name": "ana"}]}]}
    )
    fake.calls.clear()

    ensure_teams(fake.admin(), credentials, planned(cheaper))

    narrowed = planned(cheaper)[2].members[0].key_limits()
    assert ("/key/update", {"key": key, **narrowed}) in fake.calls
    assert narrowed["models"] == ["chat-small"]


def test_a_tool_key_needs_its_holder_on_the_gateway() -> None:
    ana = planned(LAB)[2].members[0]
    with pytest.raises(LabError, match="llm-bonsai apply"):
        ensure_tool_key(FakeLiteLLM({}).admin(), held(), ana, "lab/ana", Tool.openai)
    with pytest.raises(LabError, match="llm-bonsai apply"):  # the team exists, its member doesn't yet
        ensure_tool_key(FakeLiteLLM({"lab": "id-lab"}).admin(), held(), ana, "lab/ana", Tool.openai)


def test_revoke_deletes_the_key_by_alias_and_forgets_it() -> None:
    fake, credentials = FakeLiteLLM({}), held(LITELLM_KEY_LAB_OPENAI="sk-1", LITELLM_KEY_LAB="sk-team")

    assert revoke(fake.admin(), credentials, "lab", Tool.openai) is True

    assert ("/key/delete", {"key_aliases": ["connect/openai/lab"]}) in fake.calls
    assert credentials.find("LITELLM_KEY_LAB_OPENAI") is None and credentials.find("LITELLM_KEY_LAB")
    assert revoke(fake.admin(), credentials, "lab", Tool.openai) is False


def test_pruning_a_member_or_a_team_forgets_their_tool_keys_too() -> None:
    fake, credentials = FakeLiteLLM({}), held()
    ensure_teams(fake.admin(), credentials, planned(LAB))
    credentials.update({"LITELLM_KEY_LAB_BO_CLAUDE_CODE": "sk-bo", "LITELLM_KEY_LAB_OPENAI": "sk-lab"})
    without_bo = LabConfig.model_validate(
        {"models": GROUPS, "teams": [{"alias": "lab", "models": ["chat-small"], "members": [{"name": "ana"}]}]}
    )

    ensure_teams(fake.admin(), credentials, planned(without_bo), prune=True)
    assert credentials.find("LITELLM_KEY_LAB_BO_CLAUDE_CODE") is None
    assert credentials.find("LITELLM_KEY_LAB_OPENAI")

    ensure_teams(fake.admin(), credentials, planned(LabConfig()), prune=True)
    assert credentials.find("LITELLM_KEY_LAB_OPENAI") is None


@pytest.mark.parametrize(
    ("metadata", "label"),
    [
        ({"user_id": "lab/ana", "key_alias": "connect/claude-code/lab/ana"}, "lab/ana via claude-code"),
        ({"key_alias": "connect/openai/lab"}, "lab via openai"),
        ({"key_alias": "connect/env/lab", "key_exists": False}, "lab via env (deleted)"),
    ],
)
def test_usage_names_a_tool_key_after_its_holder_and_tool(metadata: dict[str, Any], label: str) -> None:
    assert key_label("lab", KeyMetadata.model_validate(metadata)) == label


def test_a_deleted_teams_alias_comes_back_from_a_tool_key() -> None:
    assert alias_from_keys([KeyMetadata(key_alias="connect/openai/lab")]) == "lab"
