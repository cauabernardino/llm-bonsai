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


@dataclass(frozen=True)
class Fit:
    """Whether a model would fit Ollama as it is: its download on the volume, and its estimated memory loaded
    next to the models loaded now."""

    download: int
    weights: int
    on_disk: bool  # Ollama has it already
    volume_free: float | None  # None when the volume's size can't be read
    memory_limit: float
    loaded_now: float
    cluster_memory: float | None = None  # what `host up` gave the cluster; None when not recorded

    @property
    def too_big(self) -> bool:
        """Whether it alone would take more than the whole cluster has, before anything else runs."""
        return self.cluster_memory is not None and self.loaded_estimate > self.cluster_memory

    @property
    def loaded_estimate(self) -> float:
        return self.weights * LOADED_PER_WEIGHT

    @property
    def fits_volume(self) -> bool | None:
        if self.on_disk:
            return True
        return None if self.volume_free is None else self.download <= self.volume_free

    @property
    def memory_left(self) -> float:
        return self.memory_limit - self.loaded_now

    @property
    def limit_needed(self) -> str | None:
        """The memory_limit that would hold it next to what's loaded now, in half GiBs; None when it already does."""
        needed = self.loaded_now + self.loaded_estimate
        if needed <= self.memory_limit:
            return None
        halves = -(-needed // HALF_GIB)  # rounded up
        return f"{int(halves * 512)}Mi"


def fit(manifest: Manifest, model: str, local: Sequence[LocalModel], loaded: Sequence[LoadedModel],
        volume: float | None, memory_limit: str, cluster_memory: float | None = None) -> Fit:  # fmt: skip
    have = {same_model(m.name) for m in local}
    limit = quantity(memory_limit) or 0.0
    return Fit(
        download=manifest.download,
        weights=manifest.weights,
        on_disk=same_model(model) in have,
        volume_free=None if volume is None else volume - sum(m.size for m in local),
        memory_limit=limit,
        loaded_now=float(sum(m.size for m in loaded if same_model(m.name) != same_model(model))),
        cluster_memory=cluster_memory,
    )


def volume_bytes(kube: Kube) -> float | None:
    """The size of Ollama's volume, where the models are kept; None when it can't be read."""
    try:
        claims = kube.kubectl_json("get", "pvc", namespace=MODELS_NAMESPACE)["items"]
    except LabError:
        return None
    sizes = [quantity(claim.get("status", {}).get("capacity", {}).get("storage")) for claim in claims]
    return sizes[0] if len(sizes) == 1 else None
