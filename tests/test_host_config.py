from pathlib import Path

import pytest

from llm_bonsai.config import host_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Cluster, HostConfig, HostSettings, Publish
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


LAN = "Bonsai.LAN"  # names are case-insensitive: read as bonsai.lan


def test_publish_turns_on_network_exposure(tmp_path: Path) -> None:
    host = load(tmp_path, f'version = 1\n[cluster]\nmemory_gib = 12\n[publish]\ndomain = "{LAN}"\nhttps = 9443\n')
    assert host.cluster == Cluster(memory_gib=12)
    assert host.publish == Publish(domain="bonsai.lan", https=9443, kubernetes=16443)
    assert "publishes HTTPS on 9443 and the Kubernetes API on 16443, as bonsai.lan" in host.describe()
    assert host.set_in_file == {"cluster.memory_gib", "publish.domain", "publish.https"}


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ('version = 1\n[publish]\ndomain = "a.lan"\nhttps = 16443\n', "must be two different ports"),
        ('version = 1\n[publish]\ndomain = "a.lan"\nhttps = 443\n', "publish.https must be between 1024 and 65535"),
        ("version = 1\n[publish]\nhttps = 9443\n", "publish.domain"),  # no default: it names this machine
        ('version = 1\n[publish]\ndomain = "localhost"\n', "every machine resolves it to itself"),
        ('version = 1\n[publish]\ndomain = "lab.localhost"\n', "every machine resolves it to itself"),
        ('version = 1\n[publish]\ndomain = "192.168.1.20"\n', "such as 192-168-1-20.sslip.io"),
        ('version = 1\n[publish]\ndomain = "under_score.lan"\n', "must be a host name"),
        (f'version = 1\n[publish]\ndomain = "{".".join(["a" * 60] * 5)}"\n', "must be a host name"),  # > 253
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
    published = HostSettings(cluster=Cluster(cpus=8), publish=Publish(domain="bonsai.lan", https=9443))
    for host in (HostSettings(), published):
        configmap = host_config.facts_configmap(host)
        assert configmap["metadata"] == {"name": "llm-bonsai-host", "namespace": "kube-system"}
        assert host_config.facts_from(configmap["data"]) == host
    assert host_config.facts_from(None) is None  # a cluster set up before the facts were recorded


def test_the_gpu_is_recorded_and_a_record_from_before_it_reads_as_none() -> None:
    gpu = HostSettings(cluster=Cluster(gpus="nvidia"))
    assert host_config.facts_from(host_config.facts_configmap(gpu)["data"]) == gpu
    assert gpu.describe() == "6 CPUs, 14 GiB, 40 GB and the NVIDIA GPU; publishes nothing (local exposure)"
    without = host_config.facts_configmap(HostSettings())["data"]
    assert "cluster.gpus" not in without  # 0.4.0's workstations read only the keys they know
    assert host_config.facts_from(without) == HostSettings()


def test_when_the_lab_host_publishes_every_page_is_https_on_its_own_host() -> None:
    access = Access(publish=Publish(domain="bonsai.lan"))
    assert access.network and access.langfuse_url == "https://langfuse.bonsai.lan:8443"
    assert access.url("gateway", "/ui") == "https://gateway.bonsai.lan:8443/ui"
    assert access.kubernetes_url == "https://bonsai.lan:16443"
    local = Access()
    assert not local.network and local.url("prometheus") == "http://localhost:9090"
    with pytest.raises(LabError, match="publishes nothing"):
        _ = local.kubernetes_url


CLUSTER = HostSettings().values()  # a whole [cluster], as recorded


@pytest.mark.parametrize(
    "data",
    [
        {"cluster.cpus": "six"},  # not a number
        {**CLUSTER, "publish.https": "8443", "publish.kubernetes": "16443"},  # before [publish] had a domain
        {**CLUSTER, "publish.domain": "localhost", "publish.https": "8443", "publish.kubernetes": "16443"},
        {**CLUSTER, "cluster.gpus": "1"},  # not a kind of GPU
        {**CLUSTER, "cluster.tpus": "1"},  # not a key
        {},  # empty
        {"cluster.cpus": "6", "cluster.disk_gb": "40"},  # part of [cluster]
    ],
)
def test_an_unreadable_record_says_to_write_it_again(data: dict[str, str]) -> None:
    with pytest.raises(LabError, match="run `llm-bonsai host up` on the lab host to write it again"):
        host_config.facts_from(data)
