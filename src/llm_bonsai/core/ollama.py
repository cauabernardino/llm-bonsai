"""What Ollama keeps on disk and in memory, against the model groups the lab config declares."""

from collections.abc import Sequence
from dataclasses import dataclass

from llm_bonsai.catalog import MODELS_NAMESPACE, OLLAMA
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.status import quantity
from llm_bonsai.errors import LabError
from llm_bonsai.models.ollama import Listed, Loaded, LoadedModel, LocalModel, Manifest


def same_model(tag: str) -> str:
    """A tag as Ollama compares them: case aside, and `:latest` without a version. A registry's port
    (host:port/name) isn't a version."""
    name = tag.lower()
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def local_models(kube: Kube, timeout_s: int = 10) -> list[LocalModel]:
    """The models Ollama has on disk, through the API server: no port-forward."""
    return list(Listed.model_validate(kube.service_get(OLLAMA, "/api/tags", timeout_s)).models)


def is_loaded(kube: Kube, model: str) -> bool:
    return any(same_model(loaded.name) == same_model(model) for loaded in loaded_models(kube))


def loaded_models(kube: Kube) -> list[LoadedModel]:
    """The models Ollama holds in memory now."""
    return list(Loaded.model_validate(kube.service_get(OLLAMA, "/api/ps")).models)


def users(config: LabConfig, model: str) -> list[str]:
    """The model groups Ollama serves `model` for."""
    return [group.name for group in config.models if group.ollama and same_model(group.ollama) == same_model(model)]


@dataclass(frozen=True)
class Download:
    model: LocalModel
    groups: tuple[str, ...]  # the model groups that use it; none: nothing serves it


def downloads(config: LabConfig, local: Sequence[LocalModel]) -> list[Download]:
    return [Download(model, tuple(users(config, model.name))) for model in sorted(local, key=lambda m: m.name)]


def missing(config: LabConfig, local: Sequence[LocalModel]) -> list[str]:
    """The models the lab config's groups name that Ollama doesn't have: `apply` pulls them."""
    have = {same_model(model.name) for model in local}
    wanted = dict.fromkeys(same_model(group.ollama) for group in config.models if group.ollama)
    return [model for model in wanted if model not in have]


def undeclared_downloads(kube: Kube, config: LabConfig) -> list[str]:
    """Models Ollama keeps on disk that no model group uses any more; nothing if the platform can't be asked."""
    try:
        # A short timeout: `config show` is mostly about the file, and the cluster may be stopped.
        local = local_models(kube, timeout_s=5)
    except LabError:
        return []
    return [download.model.name for download in downloads(config, local) if not download.groups]


# What a loaded model takes against its weights on disk: its KV cache (a 4096-token context, times
# OLLAMA_NUM_PARALLEL for a chat model) and runtime buffers. Measured on this platform's defaults on 2026-12-05:
# qwen2.5:1.5b, 940 MiB on disk, took 1.3 GiB loaded; nomic-embed-text, 262 MiB, took 371 MiB.
LOADED_PER_WEIGHT = 1.4
HALF_GIB = 2**29
MODELS_DIR = "/root/.ollama"  # where the chart mounts Ollama's volume


@dataclass(frozen=True)
class Disk:
    """What Ollama's pod sees of its disk. minikube's volumes don't hold to their claimed size, so the free space is
    the node's, shared with everything else on it."""

    free: float
    blobs: frozenset[str]  # the digests of the layers it has whole, as sha256:<hex>


def disk(kube: Kube) -> Disk:
    listed = kube.kubectl(
        "exec", "deploy/ollama", "--", "sh", "-c",
        f"df -B1 --output=avail {MODELS_DIR} | tail -n 1; ls {MODELS_DIR}/models/blobs",
        namespace=MODELS_NAMESPACE,
    ).split()  # fmt: skip
    if not listed or not listed[0].isdigit():
        raise LabError(f"couldn't read the free space on Ollama's disk from {' '.join(listed[:3])!r}")
    whole = {name.replace("sha256-", "sha256:", 1) for name in listed[1:] if not name.endswith("-partial")}
    return Disk(float(listed[0]), frozenset(whole))


def memory_of(config: LabConfig, local: Sequence[LocalModel], loaded: Sequence[LoadedModel]) -> float:
    """What the lab config's models take loaded together: as measured when one is loaded, else estimated."""
    on_disk = {same_model(model.name): model.size for model in local}
    in_memory = {same_model(model.name): model.size for model in loaded}
    declared = dict.fromkeys(same_model(group.ollama) for group in config.models if group.ollama)
    return float(sum(in_memory.get(m) or on_disk.get(m, 0) * LOADED_PER_WEIGHT for m in declared))


@dataclass(frozen=True)
class Fit:
    """Whether a model would fit Ollama: what it still has to download against the free disk, and its estimated
    memory loaded next to the lab config's models, against Ollama's limit."""

    download: int  # the layers not on disk yet
    weights: int
    disk_free: float | None  # None when Ollama's pod can't say
    memory_limit: float
    declared_memory: float  # the lab config's models, loaded together
    declared: bool  # the lab config's models include it already
    cluster_memory: float | None = None  # what `host up` gave the cluster; None when not recorded

    @property
    def loaded_estimate(self) -> float:
        return self.weights * LOADED_PER_WEIGHT

    @property
    def fits_disk(self) -> bool | None:
        return None if self.disk_free is None else self.download <= self.disk_free

    @property
    def memory_needed(self) -> float:
        return self.declared_memory + (0 if self.declared else self.loaded_estimate)

    @property
    def too_big(self) -> bool:
        """Whether it alone would take more than the whole cluster has, before anything else runs."""
        return self.cluster_memory is not None and self.loaded_estimate > self.cluster_memory

    @property
    def limit_needed(self) -> str | None:
        """The memory_limit that would hold it next to the lab config's models, in half GiBs; None when it does."""
        if self.memory_needed <= self.memory_limit:
            return None
        halves = -(-self.memory_needed // HALF_GIB)  # rounded up
        return f"{int(halves * 512)}Mi"


def fit(
    manifest: Manifest,
    model: str,
    config: LabConfig,
    local: Sequence[LocalModel],
    loaded: Sequence[LoadedModel],
    found: Disk | None,
    cluster_memory: float | None = None,
) -> Fit:
    have = found.blobs if found else frozenset[str]()
    return Fit(
        download=sum(layer.size for layer in manifest.layers if layer.digest not in have),
        weights=manifest.weights,
        disk_free=found.free if found else None,
        memory_limit=quantity(config.ollama.memory_limit) or 0.0,
        declared_memory=memory_of(config, local, loaded),
        declared=bool(users(config, model)),
        cluster_memory=cluster_memory,
    )
