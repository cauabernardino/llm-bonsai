from pathlib import Path
from typing import Any

import pytest
import tomli_w

from llm_bonsai import lab_config
from llm_bonsai.errors import LabError
from llm_bonsai.lab_config import Access, LabConfig, Ports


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


def test_no_file_means_the_defaults(tmp_path: Path) -> None:
    config = lab_config.load(tmp_path)
    assert config == LabConfig() and config.path is None
    assert config.access.langfuse_url == "http://localhost:3000"


def test_the_starter_file_spells_out_every_default(tmp_path: Path) -> None:
    config = load(tmp_path, lab_config.STARTER)
    assert config.access == Access()
    assert all(set_in_file for _, _, set_in_file in lab_config.settings(config))


def test_the_file_overrides_only_what_it_sets(tmp_path: Path) -> None:
    config = load(tmp_path, 'version = 1\n[access]\ndomain = "Bonsai.Test"\n[access.ports]\nlangfuse = 3100\n')
    assert config.access == Access(domain="bonsai.test", ports=Ports(langfuse=3100))
    assert config.set_in_file == {"access.domain", "access.ports.langfuse"}
    rows = {key: set_in_file for key, _, set_in_file in lab_config.settings(config)}
    assert rows["access.domain"] and not rows["access.ports.gateway"]
    assert config.access.url(4000, "/ui") == "http://bonsai.test:4000/ui"


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ('version = 1\n[access]\ndomian = "x"\n', "unknown key access.domian"),
        ("version = 1\nmodels = []\n", "unknown key models"),
        (
            'version = 1\n[access.ports]\nlangfuse = "3000"\n',
            "access.ports.langfuse should be a valid integer, not '3000'",
        ),
        ("version = 1\n[access.ports]\nlangfuse = true\n", "access.ports.langfuse should be a valid integer, not True"),
        ('version = 1\naccess = "localhost"\n', "access must be a table"),
        ('version = 1\n[access]\ndomain = "http://localhost"\n', "access.domain must be a host name"),
        ("version = 1\n[access.ports]\ngateway = 70000\n", "access.ports.gateway must be between 1024 and 65535"),
        ("version = 1\n[access.ports]\ngateway = 80\n", "access.ports.gateway must be between 1024 and 65535"),
        (
            f'version = 1\n[access]\ndomain = "{".".join(["a" * 60] * 5)}"\n',  # longer than 253
            "must be a host name",
        ),
        ("version = 1\n[access.ports]\ngateway = 3000\n", "three different ports"),
        ('version = 1\n[access\ndomain = "x"\n', "line 2"),
    ],
)
def test_mistakes_are_refused_with_the_key_that_is_wrong(tmp_path: Path, text: str, complaint: str) -> None:
    assert complaint in refusal(tmp_path, text)


def test_a_file_must_state_its_schema_version(tmp_path: Path) -> None:
    assert "add `version = 1`" in refusal(tmp_path, '[access]\ndomain = "localhost"\n')
    assert "positive integer" in refusal(tmp_path, 'version = "1"\n')


def test_a_file_from_a_newer_llm_bonsai_is_refused(tmp_path: Path) -> None:
    assert "upgrade llm-bonsai" in refusal(tmp_path, f"version = {lab_config.VERSION + 1}\n")


def test_older_versions_are_upgraded_one_step_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    def rename_host(document: dict[str, Any]) -> dict[str, Any]:  # a made-up v1 → v2 change
        return {"access": {"domain": document["host"]}}

    def add_port(document: dict[str, Any]) -> dict[str, Any]:
        return {"access": {**document["access"], "ports": {"langfuse": 3100}}}

    monkeypatch.setattr(lab_config, "VERSION", 3)
    monkeypatch.setattr(lab_config, "UPGRADES", {1: rename_host, 2: add_port})
    upgraded = lab_config.upgrade(Path("bonsai.toml"), {"version": 1, "host": "x.test"})
    assert upgraded == {"version": 3, "access": {"domain": "x.test", "ports": {"langfuse": 3100}}}


def test_the_effective_document_reads_back_as_the_same_config(tmp_path: Path) -> None:
    config = load(tmp_path, 'version = 1\n[access]\ndomain = "bonsai.test"\n')
    again = load(tmp_path, tomli_w.dumps(lab_config.document(config)))
    assert again.access == config.access


def test_locations_read_like_the_file() -> None:
    assert lab_config.dotted(("access", "ports", "langfuse")) == "access.ports.langfuse"
    assert lab_config.dotted(("teams", 0, "members", 1, "name")) == "teams[0].members[1].name"


def test_config_show_knows_which_step_applies_every_setting() -> None:
    assert {key for key, _, _ in lab_config.settings(LabConfig())} == set(lab_config.APPLIED_BY)


def test_only_the_addresses_port_forwards_listen_on_reach_the_lab() -> None:
    # IP literals resolve without DNS.
    assert lab_config.resolves_to_port_forwards("127.0.0.1")
    assert not lab_config.resolves_to_port_forwards("127.0.1.1")  # Debian's hostname entry: loopback, but not this
    assert not lab_config.resolves_to_port_forwards("192.0.2.1")


def test_domains_the_lab_cant_be_reached_on_get_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {"bonsai.test": True, "lan.example": False, "nowhere.example": None}
    monkeypatch.setattr(lab_config, "resolves_to_port_forwards", answers.__getitem__)
    assert lab_config.domain_warning("localhost") is None and lab_config.domain_warning("grafana.localhost") is None
    assert lab_config.domain_warning("bonsai.test") is None
    assert "doesn't listen on" in (lab_config.domain_warning("lan.example") or "")
    assert "doesn't resolve" in (lab_config.domain_warning("nowhere.example") or "")
