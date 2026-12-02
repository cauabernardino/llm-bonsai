import base64
import json
from pathlib import Path

import pytest
from fakes import FakeSecrets
from fakes import credentials as held

from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.config import env
from llm_bonsai.core.install import credentials
from llm_bonsai.errors import LabError


def test_fill_missing_adds_missing_values_and_keeps_existing_ones() -> None:
    cluster = FakeSecrets(**{"llm-bonsai-credentials": {"LITELLM_DB_PASSWORD": "keep-me"}})
    added = Credentials(cluster).fill_missing(credentials.GENERATORS)

    values = cluster.secrets["llm-bonsai-credentials"]
    assert "LITELLM_DB_PASSWORD" not in added and values["LITELLM_DB_PASSWORD"] == "keep-me"
    assert set(credentials.GENERATORS) <= set(values)
    assert values["LITELLM_MASTER_KEY"].startswith("sk-")
    assert len(values["LANGFUSE_ENCRYPTION_KEY"]) == 64
    assert cluster.writes == 1  # one write for all of them
    again = Credentials(cluster)  # the next command reads them back from the cluster
    assert again.fill_missing(credentials.GENERATORS) == [] and cluster.writes == 1


def test_component_secrets_come_from_the_credentials_not_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = held()
    lab.fill_missing(credentials.GENERATORS)
    monkeypatch.setenv("LANGFUSE_S3_PASSWORD", "from-the-shell")

    by_name = {secret["metadata"]["name"]: secret for secret in credentials.kubernetes_secrets(lab)}

    assert set(by_name) == {"litellm-master-key", "litellm-ui", "litellm-db", "litellm-langfuse", "langfuse"}
    ui = {k: base64.b64decode(v).decode() for k, v in by_name["litellm-ui"]["data"].items()}
    assert ui == {"UI_USERNAME": "admin", "UI_PASSWORD": lab.get("LITELLM_UI_PASSWORD")}
    assert ui["UI_PASSWORD"] != lab.get("LITELLM_MASTER_KEY")
    langfuse = {k: base64.b64decode(v).decode() for k, v in by_name["langfuse"]["data"].items()}
    identity = json.loads(langfuse["seaweedfs_s3_config"])["identities"][0]
    assert identity["credentials"][0]["secretKey"] == langfuse["s3-password"]
    assert langfuse["s3-password"] == lab.get("LANGFUSE_S3_PASSWORD") != "from-the-shell"
    assert by_name["langfuse"]["metadata"]["namespace"] == "observability"


def test_a_missing_value_names_the_step_that_writes_it() -> None:
    lab = held(LITELLM_MASTER_KEY="sk-x")
    with pytest.raises(
        LabError, match=r"missing from the platform's credentials \(kube-system/llm-bonsai-credentials\); "
    ):
        credentials.kubernetes_secrets(lab)
    with pytest.raises(LabError, match="run `llm-bonsai setup teams`"):
        lab.get("LITELLM_KEY_SUPPORT_BOT")
    with pytest.raises(LabError, match="run `llm-bonsai setup ingress`"):
        lab.get("PROMETHEUS_PASSWORD")


def test_set_and_remove_write_through_to_the_cluster() -> None:
    cluster = FakeSecrets()
    lab = Credentials(cluster)
    lab.set("LITELLM_KEY_SEARCH", "sk-1")
    lab.remove("LITELLM_KEY_SEARCH")
    lab.remove("LITELLM_KEY_NEVER_THERE")  # nothing to write
    assert cluster.secrets["llm-bonsai-credentials"] == {} and cluster.writes == 2


def test_a_write_sends_only_the_change_so_another_machines_survives() -> None:
    cluster = FakeSecrets(**{"llm-bonsai-credentials": {"LITELLM_MASTER_KEY": "sk-x"}})
    here, there = Credentials(cluster), Credentials(cluster)
    assert here.all() == there.all()  # both read before either writes
    there.set("LITELLM_KEY_SEARCH", "sk-there")
    here.set("LITELLM_KEY_PROMETHEUS", "sk-here")
    assert cluster.secrets["llm-bonsai-credentials"] == {
        "LITELLM_MASTER_KEY": "sk-x",
        "LITELLM_KEY_SEARCH": "sk-there",
        "LITELLM_KEY_PROMETHEUS": "sk-here",
    }


def test_a_name_that_isnt_one_says_where_the_names_are() -> None:
    with pytest.raises(LabError, match="isn't a credential's name; `llm-bonsai credentials show` lists them"):
        held().get("litellm_master_key")


def test_import_adds_only_new_values_and_refuses_to_replace_one() -> None:
    lab = held(LITELLM_MASTER_KEY="sk-x")
    assert lab.add_new({"LITELLM_MASTER_KEY": "sk-x", "LANGFUSE_SALT": "s"}) == ["LANGFUSE_SALT"]
    with pytest.raises(LabError, match="other values for LITELLM_MASTER_KEY; nothing was imported"):
        lab.add_new({"LITELLM_MASTER_KEY": "sk-other", "LANGFUSE_DB_PASSWORD": "p"})
    assert lab.find("LANGFUSE_DB_PASSWORD") is None


def test_a_backup_is_private_reads_back_and_never_overwrites(tmp_path: Path) -> None:
    values = {"LITELLM_MASTER_KEY": "sk-x", "LANGFUSE_INIT_USER_EMAIL": "admin@example.com"}
    backup = tmp_path / "backup" / "lab.env"
    env.write(backup, values)
    assert backup.stat().st_mode & 0o777 == 0o600
    assert env.read(backup) == values
    with pytest.raises(LabError, match="already exists"):
        env.write(backup, values)


def test_a_backup_reads_back_a_dollar_sign_as_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/someone")
    backup = tmp_path / "lab.env"
    env.write(backup, {"PROVIDER_API_KEY": "sk-${HOME}$x"})
    assert env.read(backup) == {"PROVIDER_API_KEY": "sk-${HOME}$x"}  # never expanded from the shell


def test_a_missing_key_still_names_the_step_that_writes_it_next_to_a_similar_name() -> None:
    lab = held(OPENAI_API_KEY="sk-o", LITELLM_KEY_SEARCH="sk-s")
    with pytest.raises(LabError, match=r"run `llm-bonsai credentials set ANTHROPIC_API_KEY`$"):
        lab.get("ANTHROPIC_API_KEY")
    with pytest.raises(LabError, match=r"run `llm-bonsai setup teams`$"):
        lab.get("LITELLM_KEY_ALICE")
