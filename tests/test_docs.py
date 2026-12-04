"""Every Markdown page: relative links and anchors resolve, and the pinned versions are the code's."""

import re
from pathlib import Path

import pytest

from llm_bonsai.config.location import infra_file
from llm_bonsai.core.install.infra import (
    CERT_MANAGER,
    CLICKHOUSE_OPERATOR,
    KUBERNETES_VERSION,
    LANGFUSE,
    LITELLM,
    OLLAMA,
    POSTGRES,
    PROMETHEUS,
    VALKEY,
)
from llm_bonsai.core.install.ingress import TRAEFIK
from llm_bonsai.core.install.preflight import TOOLS

ROOT = Path(__file__).parents[1]
PAGES = [
    *(ROOT / name for name in ("README.md", "CONTRIBUTING.md", "AGENTS.md", "GLOSSARY.md")),
    *sorted((ROOT / "docs").rglob("*.md")),
]
LINK = re.compile(r"\]\(([^)\s]+)\)")


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def anchors(page: Path) -> set[str]:
    text = re.sub(r"```.*?```", "", page.read_text(), flags=re.DOTALL)
    found: set[str] = set()
    for heading in re.findall(r"^#{1,6} (.+)$", text, flags=re.MULTILINE):
        base = slug(heading)
        anchor, n = base, 0
        while anchor in found:  # GitHub numbers repeated headings
            n += 1
            anchor = f"{base}-{n}"
        found.add(anchor)
    return found


def test_slug_matches_github() -> None:
    assert slug("Run it, check it, analyze it") == "run-it-check-it-analyze-it"
    assert slug("How it's built") == "how-its-built"
    assert slug("Phase 0: Preflight and a local cluster") == "phase-0-preflight-and-a-local-cluster"


@pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def test_relative_links_and_anchors_resolve(page: Path) -> None:
    broken: list[str] = []
    for target in LINK.findall(re.sub(r"```.*?```", "", page.read_text(), flags=re.DOTALL)):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, anchor = target.partition("#")
        linked = (page.parent / path).resolve() if path else page
        if not linked.exists() or (anchor and linked.suffix == ".md" and anchor not in anchors(linked)):
            broken.append(target)
    assert broken == []


def pinned_table() -> dict[str, list[str]]:
    """docs/pinned-versions.md's rows: each component's versions, split on " / " (chart / image)."""
    rows = re.findall(r"^\| (.+?) \| (.+?) \|$", (ROOT / "docs" / "pinned-versions.md").read_text(), re.MULTILINE)
    return {name: version.split(" / ") for name, version in rows[1:]}  # past the header


def image_tag(manifest: str) -> str:
    found = re.search(r"image: [^:\s]+:([^@\s]+)@sha256:", infra_file(manifest).read_text())
    assert found is not None, f"{manifest} has no image pinned by digest"
    return found.group(1)


def test_pinned_versions_match_what_the_code_installs() -> None:
    table = pinned_table()
    minikube = next(tool for tool in TOOLS if tool.name == "minikube").minimum
    expected = {
        f"Kubernetes (minikube {minikube[0]}.{minikube[1]})": KUBERNETES_VERSION.removeprefix("v"),
        "Ollama chart / image": OLLAMA.version,
        "LiteLLM chart / image": LITELLM.version,
        "cert-manager chart": CERT_MANAGER.version,
        "ClickHouse operator chart": CLICKHOUSE_OPERATOR.version,
        "Langfuse chart / app": LANGFUSE.version,
        "Traefik chart / image (network exposure)": TRAEFIK.version,
        "Postgres": image_tag(POSTGRES),
        "Valkey": image_tag(VALKEY),
        "Prometheus (optional)": image_tag(PROMETHEUS),
    }
    assert {name: table.get(name, ["missing"])[0] for name in expected} == expected
