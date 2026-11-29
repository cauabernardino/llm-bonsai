"""`llm-bonsai config`: write a starter bonsai.toml, and show the effective lab config."""

import sys
from enum import StrEnum

import tomli_w
from rich.text import Text

from llm_bonsai import report
from llm_bonsai.catalog import MODELS_NAMESPACE
from llm_bonsai.config import lab_config
from llm_bonsai.errors import LabError
from llm_bonsai.lab import Lab


class ShowFormat(StrEnum):
    table = "table"
    toml = "toml"


def init(lab: Lab) -> None:
    path = lab.location.home / lab_config.FILE_NAME
    if path.exists():
        raise LabError(f"{path} already exists; edit it, or delete it to start over")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(lab_config.STARTER)
    report.line(("wrote ", "bold green"), str(path), " — edit it, then `llm-bonsai config show`")


def ollama_tags(ollama_list: str) -> set[str]:
    """The model tags in `ollama list` output: its first column, after the header."""
    return {line.split()[0] for line in ollama_list.splitlines()[1:] if line.strip()}


def same_model(tag: str) -> str:
    return tag if ":" in tag else f"{tag}:latest"  # `ollama list` always shows the tag


def undeclared_downloads(lab: Lab) -> list[str]:
    """Models Ollama keeps on disk that no model group uses any more; nothing if the lab can't be asked."""
    try:
        # A short timeout: `config show` is mostly about the file, and the cluster may be stopped.
        listed = lab.kube.kubectl(
            "--request-timeout=5s", "exec", "deploy/ollama", "--", "ollama", "list", namespace=MODELS_NAMESPACE
        )
    except LabError:
        return []
    declared = {same_model(group.ollama) for group in lab.config.models}
    return sorted(tag for tag in ollama_tags(listed) if same_model(tag) not in declared)


def show(lab: Lab, fmt: ShowFormat) -> None:
    config = lab.config
    if fmt is ShowFormat.toml:
        # Not through rich, which would wrap long lines: this output is meant to be saved as a file.
        sys.stdout.write(tomli_w.dumps(lab_config.document(config)))
        return
    if config.path is None:
        source = (
            f"no {lab_config.FILE_NAME} in {lab.location.home}: built-in defaults (`llm-bonsai config init` writes one)"
        )
    else:
        source = str(config.path)
    report.line(("Lab config ", "bold"), source)
    table = report.table("setting", "value", "from", "applied by")
    for key, value, set_in_file in lab_config.settings(config):
        table.add_row(key, value, "file" if set_in_file else Text("default", style="dim"), lab_config.applied_by(key))
    report.show(table)
    undeclared = undeclared_downloads(lab)
    if undeclared:
        report.note(
            f"Ollama also has {', '.join(undeclared)} on disk, from model groups no longer declared. "
            "They stay until `llm-bonsai teardown`."
        )
    warning = lab_config.domain_warning(config.access.domain)
    if warning:
        report.line(("warning: ", "bold yellow"), warning)
