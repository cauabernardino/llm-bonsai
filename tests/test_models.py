"""Ollama's models against the lab config's model groups, and Ollama's API, against a fake."""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from llm_bonsai.cli import app
from llm_bonsai.clients import registry
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.ollama import Ollama
from llm_bonsai.config.lab_config import LabConfig, ModelGroup
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core import ollama
from llm_bonsai.errors import LabError
from llm_bonsai.models.ollama import LoadedModel, LocalModel, Manifest, PullProgress

CONFIG = LabConfig(
    models=(
        ModelGroup(name="chat-small", ollama="qwen2.5:1.5b", kind="chat"),
        ModelGroup(name="chat-cheap", ollama="qwen2.5:1.5b", kind="chat"),
        ModelGroup(name="embed", ollama="nomic-embed-text", kind="embed"),
        ModelGroup(name="cloud", provider="zai", model="glm-5.3-flash", key="ZAI_API_KEY", kind="chat"),
    )
)
ON_DISK = [LocalModel(name="qwen2.5:1.5b", size=986_000_000), LocalModel(name="qwen2.5:0.5b", size=397_000_000)]


def test_each_download_names_the_groups_that_use_it_and_a_tag_without_version_is_latest() -> None:
    found = {download.model.name: download.groups for download in ollama.downloads(CONFIG, ON_DISK)}
    assert found == {"qwen2.5:0.5b": (), "qwen2.5:1.5b": ("chat-small", "chat-cheap")}
    assert ollama.users(CONFIG, "nomic-embed-text:latest") == ["embed"]
    assert ollama.missing(CONFIG, ON_DISK) == ["nomic-embed-text:latest"]


class FakeKube(Kube):
    def __init__(self, answer: Callable[[], str]) -> None:
        super().__init__(LabLocation(home=Path("/nonexistent"), kube_context="lab-ctx"))
        self.answer = answer

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        assert "--raw" in args and args[-1] == "/api/v1/namespaces/models/services/ollama:11434/proxy/api/tags"
        return self.answer()


def test_config_show_lists_downloads_no_group_uses_and_nothing_when_ollama_cant_say() -> None:
    tags = {"models": [{"name": "qwen2.5:1.5b"}, {"name": "qwen2.5:0.5b"}, {"name": "nomic-embed-text:latest"}]}
    assert ollama.undeclared_downloads(FakeKube(lambda: json.dumps(tags)), CONFIG) == ["qwen2.5:0.5b"]

    def down() -> str:
        raise LabError("the cluster doesn't answer")

    assert ollama.undeclared_downloads(FakeKube(down), CONFIG) == []
    assert ollama.undeclared_downloads(FakeKube(lambda: "<html>503</html>"), CONFIG) == []


class FakeOllama(Ollama):
    def __init__(self, handle: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handle = handle

    def http(self) -> httpx.Client:
        return httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(self.handle))


def ndjson(*lines: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines)


def test_a_pull_streams_its_progress_and_an_error_line_stops_it() -> None:
    def pulling(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"model": "qwen2.5:0.5b"}
        return httpx.Response(200, content=ndjson(
            {"status": "pulling manifest"},
            {"status": "pulling a8b0", "digest": "sha256:a8b0", "total": 100, "completed": 40},
            {"status": "success"},
        ))  # fmt: skip

    steps = list(FakeOllama(pulling).pull("qwen2.5:0.5b"))
    assert [(s.status, s.completed) for s in steps] == [
        ("pulling manifest", None),
        ("pulling a8b0", 40),
        ("success", None),
    ]

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=ndjson({"status": "pulling manifest"}, {"error": "pull model manifest: file does not exist"})
        )

    with pytest.raises(LabError, match="couldn't pull nope:1b: pull model manifest: file does not exist"):
        list(FakeOllama(failing).pull("nope:1b"))


def test_deleting_a_model_ollama_doesnt_have_says_how_to_list_them() -> None:
    def missing(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE" and json.loads(request.content) == {"model": "qwen2.5:0.5b"}
        return httpx.Response(404, json={"error": "model 'qwen2.5:0.5b' not found"})

    with pytest.raises(LabError, match="models ls"):
        FakeOllama(missing).delete("qwen2.5:0.5b")


def test_rm_refuses_a_model_a_group_still_uses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "bonsai.toml").write_text(
        'version = 1\n[[models]]\nname = "chat-small"\nollama = "qwen2.5:1.5b"\nkind = "chat"\n'
        '[[models]]\nname = "embed"\nollama = "nomic-embed-text"\nkind = "embed"\n'
    )
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    deleted: list[str] = []

    def delete(self: Ollama, model: str) -> None:
        deleted.append(model)

    monkeypatch.setattr(Ollama, "delete", delete)
    refused = CliRunner().invoke(app, ["models", "rm", "nomic-embed-text:latest"])
    assert isinstance(refused.exception, LabError) and "embed use nomic-embed-text:latest" in str(refused.exception)
    assert deleted == []


@pytest.mark.parametrize(
    ("declared", "listed"),
    [
        ("Qwen2.5:1.5B", "qwen2.5:1.5b"),
        ("nomic-embed-text", "nomic-embed-text:latest"),
        ("localhost:5000/m", "localhost:5000/m:latest"),
    ],
)
def test_tags_match_as_ollama_compares_them(declared: str, listed: str) -> None:
    assert ollama.same_model(declared) == ollama.same_model(listed)


def test_a_pull_ollama_refuses_outright_says_to_check_the_tag() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid model name"})

    with pytest.raises(LabError, match=r"refused to pull bad name: invalid model name\. Check the name"):
        list(FakeOllama(refused).pull("bad name"))


def test_rm_asks_first_and_unloads_a_loaded_model_before_deleting_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    done: list[str] = []

    def unload(self: Ollama, model: str) -> None:
        done.append(f"unload {model}")

    def delete(self: Ollama, model: str) -> None:
        done.append(f"delete {model}")

    monkeypatch.setattr(Ollama, "unload", unload)
    monkeypatch.setattr(Ollama, "delete", delete)

    def loaded(kube: Kube, model: str) -> bool:
        return True

    def on_this_machine(self: Kube) -> None:
        return None

    monkeypatch.setattr(ollama, "is_loaded", loaded)
    monkeypatch.setattr(Kube, "remote_host", on_this_machine)
    kept = CliRunner().invoke(app, ["models", "rm", "qwen2.5:0.5b"], input="n\n")
    assert kept.exit_code == 1 and "Delete qwen2.5:0.5b from Ollama?" in kept.output and done == []
    deleted = CliRunner().invoke(app, ["models", "rm", "qwen2.5:0.5b"], input="y\n")
    assert deleted.exit_code == 0, deleted.output
    assert done == ["unload qwen2.5:0.5b", "delete qwen2.5:0.5b"]


@pytest.mark.parametrize(
    ("model", "url"),
    [
        ("qwen2.5:3b", "https://registry.ollama.ai/v2/library/qwen2.5/manifests/3b"),
        ("all-minilm", "https://registry.ollama.ai/v2/library/all-minilm/manifests/latest"),
        ("qwen2.5", "https://registry.ollama.ai/v2/library/qwen2.5/manifests/latest"),  # a dot, but no host
        ("someone/tuned:q4", "https://registry.ollama.ai/v2/someone/tuned/manifests/q4"),
        ("hf.co/bartowski/Llama-3.2-1B-GGUF:Q4_K_M", "https://hf.co/v2/bartowski/Llama-3.2-1B-GGUF/manifests/Q4_K_M"),
    ],
)
def test_a_tags_manifest_is_where_ollama_pull_finds_it(model: str, url: str) -> None:
    assert registry.manifest_url(model) == url


QWEN_3B = Manifest.model_validate(
    {
        "layers": [
            {"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:5ee4", "size": 1_929_903_008},
            {"mediaType": "application/vnd.ollama.image.license", "digest": "sha256:832d", "size": 7387},
        ]
    }
)
GEMMA_4B = Manifest.model_validate(
    {
        "layers": [
            {"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:aa", "size": 2_500_000_000},
            {"mediaType": "application/vnd.ollama.image.projector", "digest": "sha256:bb", "size": 850_000_000},
        ]
    }
)
GIB = 2**30
DEFAULTS = LabConfig()
# The defaults as measured on 2026-12-05: on disk, and loaded.
DEFAULT_LOCAL = [
    LocalModel(name="qwen2.5:1.5b", size=986_062_089),
    LocalModel(name="nomic-embed-text:latest", size=274_302_450),
]
DEFAULT_LOADED = [
    LoadedModel(name="qwen2.5:1.5b", size=1_366_179_184),
    LoadedModel(name="nomic-embed-text:latest", size=389_053_152),
]


def test_a_model_fits_by_what_it_still_downloads_and_its_memory_next_to_the_lab_configs_models() -> None:
    disk = ollama.Disk(free=400 * GIB, blobs=frozenset({"sha256:832d"}))  # the license, shared with qwen2.5:1.5b
    found = ollama.fit(QWEN_3B, "qwen2.5:3b", DEFAULTS, DEFAULT_LOCAL, DEFAULT_LOADED, disk, cluster_memory=14 * GIB)
    assert found.download == 1_929_903_008 and found.fits_disk and not found.declared and not found.too_big
    assert found.limit_needed == "4608Mi"  # 1.6 GiB of defaults + ~2.5 GiB, rounded up to half a GiB

    # The defaults counted once loaded or not: unloaded, as estimated from their size on disk.
    unloaded = ollama.fit(QWEN_3B, "qwen2.5:3b", DEFAULTS, DEFAULT_LOCAL, [], disk)
    assert unloaded.limit_needed == "4608Mi"
    assert ollama.fit(QWEN_3B, "qwen2.5:3b", DEFAULTS, [], [], ollama.Disk(GIB, frozenset())).fits_disk is False
    assert ollama.fit(QWEN_3B, "qwen2.5:3b", DEFAULTS, [], [], None).fits_disk is None


def test_a_declared_model_counts_once_and_a_vision_models_projector_counts_as_memory() -> None:
    have = ollama.Disk(free=0.0, blobs=frozenset({"sha256:5ee4", "sha256:832d"}))
    chat = LabConfig(models=(*DEFAULTS.models[1:], ModelGroup(name="chat", ollama="qwen2.5:3b", kind="chat")))
    found = ollama.fit(QWEN_3B, "qwen2.5:3b", chat, [], [], have)
    assert found.download == 0 and found.fits_disk and found.declared
    assert GEMMA_4B.weights == 3_350_000_000
    assert ollama.fit(GEMMA_4B, "gemma3:4b", DEFAULTS, [], [], None, cluster_memory=4 * GIB).too_big


def test_ollamas_disk_is_what_its_pod_sees_with_whole_blobs_only() -> None:
    class Pod(FakeKube):
        def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
            assert args[:2] == ("exec", "deploy/ollama") and namespace == "models"
            return "449940201472\nsha256-0a10\nsha256-65ec\nsha256-a8b0-partial\n"

    found = ollama.disk(Pod(lambda: ""))
    assert found.free == 449940201472 and found.blobs == {"sha256:0a10", "sha256:65ec"}


def test_a_tag_the_registry_doesnt_know_points_at_the_library(monkeypatch: pytest.MonkeyPatch) -> None:
    def get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(404, text="not found", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(
        registry.NotInRegistry, match=r"no model qwen2.5:nope in Ollama's registry: .*ollama.com/library"
    ):
        registry.manifest("qwen2.5:nope")


def cli_pull(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, manifest: Callable[[str], Manifest], free: float
) -> tuple[Any, list[str]]:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    pulled: list[str] = []

    def disk(kube: Kube) -> ollama.Disk:
        return ollama.Disk(free, frozenset())

    def pull(self: Ollama, model: str) -> Iterator[PullProgress]:
        pulled.append(model)
        return iter(())

    def on_this_machine(self: Kube) -> None:
        return None

    monkeypatch.setattr(registry, "manifest", manifest)
    monkeypatch.setattr(ollama, "disk", disk)
    monkeypatch.setattr(Ollama, "pull", pull)
    monkeypatch.setattr(Kube, "remote_host", on_this_machine)
    return CliRunner().invoke(app, ["models", "pull", "qwen2.5:3b"]), pulled


def test_pull_refuses_a_download_the_disk_has_no_room_for(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def manifest(model: str) -> Manifest:
        return QWEN_3B

    refused, pulled = cli_pull(monkeypatch, tmp_path, manifest, free=1.0 * GIB)
    assert isinstance(refused.exception, LabError) and "needs 1.8 GiB more on disk" in str(refused.exception)
    assert pulled == []


def test_a_registry_this_machine_cant_reach_only_warns_and_ollama_pulls_anyway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unreachable(model: str) -> Manifest:
        raise LabError("couldn't reach registry.ollama.ai to look qwen2.5:3b up: [Errno 8] nodename nor servname")

    pulled_anyway, pulled = cli_pull(monkeypatch, tmp_path, unreachable, free=0.0)
    assert pulled_anyway.exit_code == 0, pulled_anyway.output
    assert pulled == ["qwen2.5:3b"] and "pulling without checking the free disk first" in pulled_anyway.output

    def unknown(model: str) -> Manifest:
        raise registry.NotInRegistry("no model qwen2.5:3b in Ollama's registry")

    refused, pulled = cli_pull(monkeypatch, tmp_path, unknown, free=0.0)
    assert isinstance(refused.exception, registry.NotInRegistry) and pulled == []
