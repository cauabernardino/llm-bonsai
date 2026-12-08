"""Ollama's API: the models it keeps on disk, the ones loaded in memory, and a pull's progress."""

from datetime import datetime
from typing import Annotated

from llm_bonsai.models.base import ApiRecord, null_as


class LocalModel(ApiRecord):
    """A model on disk, as /api/tags lists it."""

    name: str
    size: int = 0  # bytes on disk
    modified_at: datetime | None = None


class LoadedModel(ApiRecord):
    """A model in memory, as /api/ps lists it."""

    name: str
    size: int = 0  # bytes in memory, KV cache included
    size_vram: int = 0  # the part of it on the GPU
    context_length: int | None = None
    expires_at: datetime | None = None


class Listed(ApiRecord):
    models: Annotated[tuple[LocalModel, ...], null_as(())] = ()


class Loaded(ApiRecord):
    models: Annotated[tuple[LoadedModel, ...], null_as(())] = ()


class PullProgress(ApiRecord):
    """One line of /api/pull's stream: a status, and while a layer downloads, its bytes."""

    status: str = ""
    digest: str | None = None
    total: int | None = None
    completed: int | None = None
    error: str | None = None


class Layer(ApiRecord):
    media_type: str = ""
    digest: str = ""
    size: int = 0


class Manifest(ApiRecord):
    """A model's manifest in Ollama's registry: the layers `ollama pull` downloads."""

    layers: Annotated[tuple[Layer, ...], null_as(())] = ()

    @property
    def download(self) -> int:
        return sum(layer.size for layer in self.layers)

    @property
    def weights(self) -> int:
        """What Ollama loads into memory: the model, and a vision model's projector."""
        return sum(layer.size for layer in self.layers if layer.media_type.endswith((".model", ".projector")))
