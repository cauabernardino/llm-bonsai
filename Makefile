# Shortcuts for the common flows. The CLI is the real interface: `uv run llm-bonsai --help`.
CLI := uv run llm-bonsai

.PHONY: preflight cluster up down nuke bootstrap smoke ui check

preflight:
	$(CLI) setup preflight

cluster:
	$(CLI) setup cluster

up:
	$(CLI) setup all

down:
	$(CLI) teardown

nuke:
	$(CLI) teardown --cluster

bootstrap:
	$(CLI) setup teams

smoke:
	$(CLI) probe smoke

# Langfuse, the LiteLLM UI and Prometheus in the browser (localhost:3000, :4000, :9090 by default), until Ctrl-C.
ui:
	$(CLI) ui

# Lint, type-check (mypy and pyright, both strict) and unit-test the package (no cluster needed).
check:
	uv run ruff check
	uv run ruff format --check
	uv run mypy
	uv run pyright
	uv run pytest
