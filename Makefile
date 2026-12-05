# Shortcuts for the common flows. The CLI is the real interface: `uv run llm-bonsai --help`.
CLI := uv run llm-bonsai

.PHONY: help preflight cluster up down nuke smoke ui check infra

help: ## List these shortcuts (a new lab: make preflight cluster up smoke)
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | expand -t 12

preflight: ## host check: check this machine, read-only
	$(CLI) host check

cluster: ## host up: the platform's own minikube profile
	$(CLI) host up

up: ## apply: install the platform, or bring it up to date
	$(CLI) apply

down: ## teardown: remove the platform and its data, keep the cluster
	$(CLI) teardown

nuke: ## host down: delete the cluster too
	$(CLI) host down

smoke: ## probe smoke: end-to-end check
	$(CLI) probe smoke

ui: ## ui: the web pages on localhost:3000, :4000 and :9090 by default, until Ctrl-C
	$(CLI) ui

check: ## ruff, mypy and pyright (strict), pytest: no cluster needed
	uv run ruff check
	uv run ruff format --check
	uv run mypy
	uv run pyright
	uv run pytest

infra: ## render the charts and manifests and validate them with kubeconform: needs helm and kubeconform
	uv run python scripts/check_infra.py
