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
from llm_bonsai.models.lab import Chart

CHARTS = {
    "Ollama chart / image": OLLAMA,
    "LiteLLM chart / image": LITELLM,
    "cert-manager chart": CERT_MANAGER,
    "ClickHouse operator chart": CLICKHOUSE_OPERATOR,
    "Langfuse chart / app": LANGFUSE,
    "Traefik chart / image (network exposure)": TRAEFIK,
}
ROOT = Path(__file__).parents[1]
PAGES = [
    *(ROOT / name for name in ("README.md", "CONTRIBUTING.md", "AGENTS.md", "GLOSSARY.md", "SECURITY.md")),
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


def pinned_table() -> dict[str, tuple[str, str]]:
    """docs/pinned-versions.md's rows: each component's first version (the chart's, before " / ") and where from."""
    rows = re.findall(
        r"^\| (.+?) \| (.+?) \| (.+?) \|$", (ROOT / "docs" / "pinned-versions.md").read_text(), re.MULTILINE
    )
    return {name: (version.split(" / ")[0], source) for name, version, source in rows[1:]}  # past the header


def chart_row(chart: Chart) -> tuple[str, str]:
    source = f"`{chart.chart}` from {chart.repo}" if chart.repo else f"`{chart.chart}`"
    return chart.version, source


def image_row(manifest: str) -> tuple[str, str]:
    found = re.search(r"image: ([^:\s]+):([^@\s]+)@sha256:", infra_file(manifest).read_text())
    assert found is not None, f"{manifest} has no image pinned by digest"
    return found.group(2), f"image `{found.group(1)}`"


def langfuse_postgres_row() -> tuple[str, str]:
    """The one image tag a values file pins: Langfuse's Postgres, an image the chart names `postgres`."""
    assert LANGFUSE.values is not None
    found = re.search(
        r'^postgresql:\n(?:  .*\n)*?  image:\n    tag: "([^"]+)"', infra_file(LANGFUSE.values).read_text(), re.M
    )
    assert found is not None, "Langfuse's values no longer pin postgresql.image.tag"
    return found.group(1), "image `postgres`"


# Renovate finds the versions it bumps by these rows' text and the values files' first lines
# (.github/renovate.json5), so both must keep the form these tests check.
def test_pinned_versions_match_what_the_code_installs() -> None:
    minikube = next(tool for tool in TOOLS if tool.name == "minikube").minimum
    expected = {
        f"Kubernetes (minikube {minikube[0]}.{minikube[1]})": (
            KUBERNETES_VERSION.removeprefix("v"),
            "`minikube start --kubernetes-version`",
        ),
        **{name: chart_row(chart) for name, chart in CHARTS.items()},
        "Postgres": image_row(POSTGRES),
        "Valkey": image_row(VALKEY),
        "Prometheus (optional)": image_row(PROMETHEUS),
        "Langfuse's Postgres": langfuse_postgres_row(),
    }
    table = pinned_table()
    assert {name: table.get(name) for name in expected} == expected


@pytest.mark.parametrize("chart", [chart for chart in CHARTS.values() if chart.values], ids=lambda chart: chart.release)
def test_values_files_name_their_chart_and_version(chart: Chart) -> None:
    assert chart.values is not None
    first_line = infra_file(chart.values).read_text().splitlines()[0]
    assert first_line.startswith(
        f"# Chart {chart.chart} {chart.version}" + (f" from {chart.repo} " if chart.repo else "")
    )
