"""What Ollama keeps on disk, against the model groups the lab config declares."""

from llm_bonsai.catalog import MODELS_NAMESPACE
from llm_bonsai.clients.lab import Lab
from llm_bonsai.errors import LabError


def ollama_tags(ollama_list: str) -> set[str]:
    """The model tags in `ollama list` output: its first column, after the header."""
    return {line.split()[0] for line in ollama_list.splitlines()[1:] if line.strip()}


def same_model(tag: str) -> str:
    return tag if ":" in tag else f"{tag}:latest"  # `ollama list` always shows the tag


def undeclared_downloads(lab: Lab) -> list[str]:
    """Models Ollama keeps on disk that no model group uses any more; nothing if the platform can't be asked."""
    try:
        # A short timeout: `config show` is mostly about the file, and the cluster may be stopped.
        listed = lab.kube.kubectl(
            "--request-timeout=5s", "exec", "deploy/ollama", "--", "ollama", "list", namespace=MODELS_NAMESPACE
        )
    except LabError:
        return []
    declared = {same_model(group.ollama) for group in lab.config.models if group.ollama}
    return sorted(tag for tag in ollama_tags(listed) if same_model(tag) not in declared)
