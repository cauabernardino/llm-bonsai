"""The README, CONTRIBUTING and docs/: relative links and anchors resolve; the README lists every section."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
PAGES = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", *sorted((ROOT / "docs").glob("*.md"))]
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


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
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


def test_readme_contents_lists_every_section() -> None:
    readme = ROOT / "README.md"
    text = readme.read_text()
    sections = {slug(h) for h in re.findall(r"^## (.+)$", text, flags=re.MULTILINE)} - {"contents"}
    contents = text.split("## Contents", 1)[1].split("\n## ", 1)[0]
    listed = {target.removeprefix("#") for target in LINK.findall(contents)}
    assert sections - listed == set()
