from pathlib import Path

import pytest

from llm_bonsai.config import host_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Cluster, HostConfig, HostSettings, Publish
from llm_bonsai.config.lab_config import AccessSettings
from llm_bonsai.errors import LabError


def load(home: Path, text: str) -> HostConfig:
    (home / host_config.FILE_NAME).write_text(text)
    return host_config.load(home)


def test_no_host_toml_means_a_default_cluster_that_publishes_nothing(tmp_path: Path) -> None:
    host = host_config.load(tmp_path)
    assert host == HostConfig() and host.publish is None
    assert host.describe() == "6 CPUs, 14 GiB and 40 GB; publishes nothing (local exposure)"


def test_the_starter_spells_out_the_defaults(tmp_path: Path) -> None:
    host = load(tmp_path, host_config.STARTER)
    assert host.cluster == Cluster() and host.publish is None  # [publish] is an example, commented out


def test_publish_turns_on_network_exposure(tmp_path: Path) -> None:
    host = load(tmp_path, "version = 1\n[cluster]\nmemory_gib = 12\n[publish]\nhttps = 9443\n")
    assert host.cluster == Cluster(memory_gib=12)
    assert host.publish == Publish(https=9443, kubernetes=16443)
    assert "publishes HTTPS on 9443 and the Kubernetes API on 16443" in host.describe()


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("version = 1\n[publish]\nhttps = 16443\n", "must be two different ports"),
        ("version = 1\n[publish]\nhttps = 443\n", "publish.https must be between 1024 and 65535"),
        ("version = 1\n[cluster]\nmemory_gib = 2\n", "cluster.memory_gib should be greater than or equal to 4"),
        ("version = 1\n[cluster]\ncpu = 4\n", "unknown key cluster.cpu"),
        ("[cluster]\ncpus = 4\n", "add `version = 1`"),
    ],
)
def test_a_wrong_host_toml_is_refused_with_the_key(tmp_path: Path, text: str, complaint: str) -> None:
    with pytest.raises(LabError, match=complaint):
        load(tmp_path, text)


def test_init_never_overwrites_host_toml(tmp_path: Path) -> None:
    path = host_config.write_starter(tmp_path / "new-home")
    assert path.read_text() == host_config.STARTER
    with pytest.raises(LabError, match="already exists"):
        host_config.write_starter(tmp_path / "new-home")


def test_the_recorded_facts_read_back_as_the_host_config_that_wrote_them() -> None:
    for host in (HostSettings(), HostSettings(cluster=Cluster(cpus=8), publish=Publish(https=9443))):
        configmap = host_config.facts_configmap(host)
        assert configmap["metadata"] == {"name": "llm-bonsai-host", "namespace": "kube-system"}
        assert host_config.facts_from(configmap["data"]) == host
    assert host_config.facts_from(None) is None  # a cluster set up before the facts were recorded


def test_when_the_lab_host_publishes_every_page_is_https_on_its_own_host() -> None:
    access = Access.of(AccessSettings(domain="bonsai.lan"), Publish())
    assert access.network and access.langfuse_url == "https://langfuse.bonsai.lan:8443"
    assert access.url("gateway", "/ui") == "https://gateway.bonsai.lan:8443/ui"
    assert access.kubernetes_url == "https://bonsai.lan:16443"
    local = Access.of(AccessSettings(domain="bonsai.lan"), None)
    assert not local.network and local.url("prometheus") == "http://bonsai.lan:9090"
    with pytest.raises(LabError, match="publishes nothing"):
        _ = local.kubernetes_url


@pytest.mark.parametrize(
    ("domain", "complaint"),
    [
        ("localhost", "every machine resolves it to itself"),
        ("lab.localhost", "every machine resolves it to itself"),
        ("192.168.1.20", "such as 192-168-1-20.sslip.io"),
    ],
)
def test_a_published_lab_needs_a_domain_other_machines_can_resolve(domain: str, complaint: str) -> None:
    with pytest.raises(LabError, match=complaint):
        Access(domain=domain, publish=Publish())
    Access(domain=domain)  # fine for local exposure


@pytest.mark.parametrize(
    "data",
    [
        {"cluster.cpus": "six"},  # not a number
        {"publish.https": "8443"},  # half of [publish]
        {"cluster.gpus": "1"},  # not a key
    ],
)
def test_an_unreadable_record_says_to_write_it_again(data: dict[str, str]) -> None:
    with pytest.raises(LabError, match="run `llm-bonsai setup cluster` on the lab host to write it again"):
        host_config.facts_from(data)
