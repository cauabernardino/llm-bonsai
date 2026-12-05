"""What Ollama keeps on disk and in memory, against the model groups the lab config declares."""

from collections.abc import Sequence
from dataclasses import dataclass

from llm_bonsai.catalog import MODELS_NAMESPACE, OLLAMA
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.core.status import quantity
from llm_bonsai.errors import LabError
from llm_bonsai.models.ollama import Listed, Loaded, LoadedModel, LocalModel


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


def volume_bytes(kube: Kube) -> float | None:
    """The size of Ollama's volume, where the models are kept; None when it can't be read."""
    try:
        claims = kube.kubectl_json("get", "pvc", namespace=MODELS_NAMESPACE)["items"]
    except LabError:
        return None
    sizes = [quantity(claim.get("status", {}).get("capacity", {}).get("storage")) for claim in claims]
    return sizes[0] if len(sizes) == 1 else None
