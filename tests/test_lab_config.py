import re
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from llm_bonsai.config import lab_config, toml_file
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import LabConfig, Ports
from llm_bonsai.config.location import infra_file
from llm_bonsai.core import pages
from llm_bonsai.errors import LabError


def write(tmp_path: Path, text: str) -> Path:
    (tmp_path / "bonsai.toml").write_text(text)
    return tmp_path


def load(tmp_path: Path, text: str) -> LabConfig:
    return lab_config.load(write(tmp_path, text))


def refusal(tmp_path: Path, text: str) -> str:
    with pytest.raises(LabError) as raised:
        load(tmp_path, text)
    message = str(raised.value)
    assert message.startswith(str(tmp_path / "bonsai.toml")), "every error names the file"
    return message


CHAT = '[[models]]\nname = "chat"\nollama = "llama3.2:1b"\nkind = "chat"\n'
EMBED = '[[models]]\nname = "vectors"\nollama = "all-minilm"\nkind = "embed"\n'
TEAM = '[[teams]]\nalias = "search"\nmodels = ["chat-small"]\nrpm_limit = 60\nmax_budget = 10.0\n'


def test_no_file_means_the_defaults(tmp_path: Path) -> None:
    config = lab_config.load(tmp_path)
    assert config == LabConfig() and config.path is None
    assert Access(config.ports).langfuse_url == "http://localhost:3000"


def test_the_starter_file_spells_out_every_default(tmp_path: Path) -> None:
    config = load(tmp_path, lab_config.starter("Jane.Doe"))
    assert config.ports == Ports()
    assert all(set_in_file for _, _, set_in_file in lab_config.settings(config))
    # The platform's own team, with the person who ran `config init` in it, on the default chat group.
    (team,) = config.teams
    assert (team.alias, team.models, [m.name for m in team.members]) == ("lab", ("chat-small",), ["jane-doe"])
    assert "chat --as lab/jane-doe" in lab_config.starter("Jane.Doe")


def test_a_login_name_becomes_a_valid_member_name() -> None:
    assert [lab_config.member_name(user) for user in ("cbernardino", "Jane.Doe", "x_1", "--", "")] == [
        "cbernardino",
        "jane-doe",
        "x-1",
        "me",
        "me",
    ]
    assert lab_config.member_name("x" * 70) == "x" * 63
    assert lab_config.member_name("José") == "jose"
    assert lab_config.member_name("CORP\\Jane") == "corp-jane"


def test_the_file_overrides_only_what_it_sets(tmp_path: Path) -> None:
    config = load(tmp_path, "version = 1\n[ports]\nlangfuse = 3100\n")
    assert config.ports == Ports(langfuse=3100)
    assert config.set_in_file == {"ports.langfuse"}
    rows = {key: set_in_file for key, _, set_in_file in lab_config.settings(config)}
    assert rows["ports.langfuse"] and not rows["ports.gateway"]
    assert Access(config.ports).url("langfuse", "/login") == "http://localhost:3100/login"


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("version = 1\n[ports]\nlangfsue = 3100\n", "unknown key ports.langfsue"),
        ("version = 1\nmodles = []\n", "unknown key modles"),
        ("version = 1\nmodels = []\n", 'needs at least one kind = "chat" and one kind = "embed"'),
        ('version = 1\n[[models]]\nname = "x"\nollama = "a"\nkind = "chat"\n', 'one kind = "embed"'),
        (f"version = 1\n{CHAT}{CHAT}{EMBED}", "each name must be unique, but chat repeats"),
        (
            'version = 1\n[[models]]\nname = "x"\nollama = "a"\nkind = "image"\n',
            "models[0].kind should be 'chat' or 'embed'",
        ),
        ('version = 1\n[[models]]\nname = "x"\nkind = "chat"\n', "models[0] needs ollama, or provider, model and key"),
        (
            f'version = 1\n{CHAT}{EMBED}[[models]]\nname = "x"\nkind = "chat"\nprovider = "zai"\nmodel = "m"\n',
            "models[2] needs ollama, or provider, model and key",
        ),
        (
            f'version = 1\n{CHAT}{EMBED}[[models]]\nname = "x"\nkind = "chat"\nollama = "a"\nprovider = "zai"\n',
            "models[2] takes either ollama, or provider, model and key, not both",
        ),
        (
            f'version = 1\n{CHAT}{EMBED}[[models]]\nname = "x"\nkind = "chat"\nprovider = "zai"\nmodel = "m"\n'
            'key = "ZAI_API_KEY"\nprice = { input = 1.0 }\n',
            "models[2].price: only for Ollama groups",
        ),
        (
            f'version = 1\n{CHAT}{EMBED}[[models]]\nname = "x"\nkind = "chat"\nprovider = "zai"\nmodel = "m"\n'
            'key = "LITELLM_MASTER_KEY"\n',
            "models[2].key must be a credential's name ending in _API_KEY",
        ),
        (
            'version = 1\n[[models]]\nname = "x"\nkind = "chat"\nprovider = "zai"\nmodel = "m"\nkey = "ZAI_API_KEY"\n'
            f"{EMBED}",
            'one kind = "embed" model group served by Ollama',
        ),
        (
            'version = 1\n[[models]]\nname = "x"\nollama = "a"\nkind = "chat"\nprize = 1\n',
            "unknown key models[0].prize (expected one of: name, kind, ollama, price, provider, model, key)",
        ),
        (
            f'version = 1\n{EMBED}[[models]]\nname = "chat-broken"\nollama = "a"\nkind = "chat"\n',
            "models[1].name is the probes' own",
        ),
        (
            f'version = 1\n{EMBED}[[models]]\nname = "Big Model"\nollama = "a"\nkind = "chat"\n',
            "models[1].name must be up to 63 lowercase",
        ),
        (f"version = 1\n{CHAT}{EMBED}[[models.price]]\n", "models[1].price must be a table"),
        ('version = 1\n[ollama]\nmemory_limit = "512Mi"\n', "at least 1Gi"),
        (
            'version = 1\n[[models]]\nname = "x"\nollama = "library/llama3.2:1b"\nkind = "chat"\n',
            "leave out the default namespace: 'llama3.2:1b'",
        ),
        ('version = 1\n[models]\nname = "x"\n', "models must be an array of tables, written [[models]]"),
        (
            f'version = 1\n{EMBED}[[models]]\nname = "chat-"\nollama = "a"\nkind = "chat"\n',
            "models[1].name must be up to 63",
        ),
        ('version = 1\n[ollama]\nmemory_limit = "3G"\n', "a memory quantity such as 2560Mi"),
        (
            'version = 1\n[ports]\nlangfuse = "3000"\n',
            "ports.langfuse should be a valid integer, not '3000'",
        ),
        ("version = 1\n[ports]\nlangfuse = true\n", "ports.langfuse should be a valid integer, not True"),
        ("version = 1\nports = 3000\n", "ports must be a table"),
        ("version = 1\n[ports]\ngateway = 70000\n", "ports.gateway must be between 1024 and 65535"),
        ("version = 1\n[ports]\ngateway = 80\n", "ports.gateway must be between 1024 and 65535"),
        ("version = 1\n[ports]\ngateway = 3000\n", "must all be different"),
        # Whether the lab host publishes the platform is host.toml's to say now, not bonsai.toml's.
        ('version = 1\n[access]\ndomain = "bonsai.lan"\n', "unknown key access"),  # moved to host.toml
        ("version = 1\n[ports]\nhttps = 8443\n", "unknown key ports.https"),
        ("version = 1\n[ports\nlangfuse = 3100\n", "line 2"),
        (
            'version = 1\n[[teams]]\nalias = "search"\nmodels = ["chat-large"]\n',
            "teams[0].models: chat-large isn't a declared",
        ),
        ('version = 1\n[[teams]]\nalias = "search"\n', "teams[0].models is required"),
        (
            'version = 1\n[[teams]]\nalias = "search"\nmodels = []\n',
            "teams[0].models must name at least one model group",
        ),
        ('version = 1\n[[teams]]\nalias = "support-bot"\nmodels = ["embed"]\n', "teams[0].alias is a probe team"),
        ('version = 1\n[[teams]]\nalias = "a.b"\nmodels = ["embed"]\n', "teams[0].alias must be up to 63"),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nmodels = ["embed"]\n',
            "teams[0].members[0].models: embed isn't in the team's models",
        ),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nrpm_limit = 61\n',
            "teams[0].members[0].rpm_limit: 61 is more than the team's 60",
        ),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\n[[teams.members]]\nname = "alice"\n',
            "teams[0].members: each name must be unique, but alice repeats",
        ),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nrole = "admin"\n',
            "unknown key teams[0].members[0].role (expected one of: name, models, rpm_limit, max_budget)",
        ),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\n'
            '[[teams]]\nalias = "search-alice"\nmodels = ["embed"]\n',
            "teams[1]: its key would be saved as LITELLM_KEY_SEARCH_ALICE, like teams[0].members[0]'s",
        ),
        ('version = 1\n[[teams]]\nalias = "prometheus"\nmodels = ["embed"]\n', "like the Prometheus scrape key's"),
        (f"version = 1\n{TEAM}{TEAM}", "teams: each alias must be unique, but search repeats"),
        (
            f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nmodels = []\n',
            "members[0].models must name at least one",
        ),
    ],
)
def test_mistakes_are_refused_with_the_key_that_is_wrong(tmp_path: Path, text: str, complaint: str) -> None:
    assert complaint in refusal(tmp_path, text)


def test_a_file_must_state_its_schema_version(tmp_path: Path) -> None:
    assert "add `version = 1`" in refusal(tmp_path, "[ports]\nlangfuse = 3100\n")
    assert "positive integer" in refusal(tmp_path, 'version = "1"\n')


def test_a_file_from_a_newer_llm_bonsai_is_refused(tmp_path: Path) -> None:
    assert "upgrade llm-bonsai" in refusal(tmp_path, f"version = {lab_config.VERSION + 1}\n")


def test_older_versions_are_upgraded_one_step_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename_host(document: dict[str, Any]) -> dict[str, Any]:  # a made-up v1 → v2 change
        return {"ports": {"langfuse": document["langfuse_port"]}}

    def add_port(document: dict[str, Any]) -> dict[str, Any]:
        return {"ports": {**document["ports"], "gateway": 4100}}

    monkeypatch.setattr(lab_config, "VERSION", 3)
    monkeypatch.setattr(lab_config, "UPGRADES", {1: rename_host, 2: add_port})
    upgraded = lab_config.upgrade(Path("bonsai.toml"), {"version": 1, "langfuse_port": 3100})
    assert upgraded == {"version": 3, "ports": {"langfuse": 3100, "gateway": 4100}}


def test_the_effective_document_reads_back_as_the_same_config(tmp_path: Path) -> None:
    config = load(tmp_path, "version = 1\n[ports]\nlangfuse = 3100\n")
    again = load(tmp_path, tomli_w.dumps(lab_config.document(config)))
    assert again.ports == config.ports


def test_locations_read_like_the_file() -> None:
    assert toml_file.dotted(("ports", "langfuse")) == "ports.langfuse"
    assert toml_file.dotted(("teams", 0, "members", 1, "name")) == "teams[0].members[1].name"


def test_config_show_knows_which_step_applies_every_setting() -> None:
    steps = {key: lab_config.applied_by(key) for key, _, _ in lab_config.settings(LabConfig())}
    assert steps["ports.langfuse"] == "apply, then ui" and steps["ports.gateway"] == "ui"
    assert steps["models[1]"] == "apply" and steps["ollama.memory_limit"] == "apply"


def test_with_network_exposure_the_page_hosts_must_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = {f"{name}bonsai.lan" for name in ("", "langfuse.", "gateway.", "prometheus.")}
    monkeypatch.setattr(pages, "resolves", {*resolved, "langfuse.other.lan"}.__contains__)
    assert pages.domain_warning(Access(publish=Publish(domain="bonsai.lan"))) is None
    warning = pages.domain_warning(Access(publish=Publish(domain="other.lan"))) or ""
    assert warning.startswith("not resolved on this machine: gateway.other.lan, prometheus.other.lan, other.lan.")
    assert pages.domain_warning(Access()) is None  # localhost, where `ui` forwards


def test_declared_models_replace_the_defaults_and_the_first_of_each_kind_is_the_default(tmp_path: Path) -> None:
    config = load(
        tmp_path, f'version = 1\n{EMBED}{CHAT}[[models]]\nname = "chat-big"\nollama = "qwen2.5:7b"\nkind = "chat"\n'
    )
    assert [group.name for group in config.models] == ["vectors", "chat", "chat-big"]
    assert (config.default_chat, config.default_embed) == ("chat", "vectors")
    assert "models" in config.set_in_file and "ollama.memory_limit" not in config.set_in_file


def test_without_models_the_lab_keeps_its_two_defaults() -> None:
    config = LabConfig()
    assert (config.default_chat, config.default_embed) == ("chat-small", "embed")
    assert config.models[0].price == lab_config.Price(input=0.0001, output=0.0002)


def test_config_show_lists_one_row_per_model_group() -> None:
    rows = {key: value for key, value, _ in lab_config.settings(LabConfig())}
    assert rows["models[0]"] == "chat-small: chat, Ollama qwen2.5:1.5b, $0.0001/$0.0002 per token in/out"
    assert rows["models[1]"] == "embed: embed, Ollama nomic-embed-text"


@pytest.mark.parametrize(
    "tag",
    ["qwen2.5:1.5b", "llama3.2", "qwen2.5:1.5b-instruct-q4_K_M", "hf.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M"],
)
def test_real_ollama_tags_are_accepted(tmp_path: Path, tag: str) -> None:
    config = load(tmp_path, f'version = 1\n{EMBED}[[models]]\nname = "chat"\nollama = "{tag}"\nkind = "chat"\n')
    assert config.first("chat").ollama == tag


def test_the_memory_floor_is_ollamas_request() -> None:
    values = infra_file("ollama/values.yaml").read_text()
    assert re.search(r"^  requests:\n    cpu: \S+\n    memory: 1Gi$", values, re.MULTILINE)


def test_ollamas_settings_are_optional_and_checked(tmp_path: Path) -> None:
    tuned = load(
        tmp_path, 'version = 1\n[ollama]\nmax_loaded_models = 1\ncontext_length = 8192\nkv_cache_type = "q8_0"\n'
    )
    assert (tuned.ollama.max_loaded_models, tuned.ollama.context_length, tuned.ollama.kv_cache_type) == (
        1,
        8192,
        "q8_0",
    )
    assert "ollama.kv_cache_type" not in dict((key, value) for key, value, _ in lab_config.settings(LabConfig()))
    for wrong in ('kv_cache_type = "q2_K"', "context_length = 100", "max_loaded_models = 0", 'context_length = "8k"'):
        with pytest.raises(LabError):
            load(tmp_path, f"version = 1\n[ollama]\n{wrong}\n")


def test_every_setting_needs_a_setup_step() -> None:
    with pytest.raises(LookupError, match="add it to APPLIED_BY"):
        lab_config.applied_by("tunnels.timeout")


def test_teams_and_members_read_back_from_the_effective_document(tmp_path: Path) -> None:
    text = f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nmax_budget = 2\n[[teams.members]]\nname = "bob"\n'
    config = load(tmp_path, text)
    assert [member.name for member in config.teams[0].members] == ["alice", "bob"]
    assert config.teams[0].members[0].max_budget == 2.0 and config.teams[0].members[1].models is None
    assert load(tmp_path, tomli_w.dumps(lab_config.document(config))).teams == config.teams


def test_config_show_lists_one_row_per_team_with_its_members(tmp_path: Path) -> None:
    config = load(tmp_path, f'version = 1\n{TEAM}[[teams.members]]\nname = "alice"\nrpm_limit = 10\n')
    rows = {key: (value, set_in_file) for key, value, set_in_file in lab_config.settings(config)}
    assert rows["teams[0]"] == (
        "search: chat-small; 60 requests/min, $10 budget; members alice (10 requests/min)",
        True,
    )
    assert lab_config.applied_by("teams[0]").startswith("apply")
    assert dict((k, v) for k, v, _ in lab_config.settings(LabConfig()))["teams"].startswith("none besides")
