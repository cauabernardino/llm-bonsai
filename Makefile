# Shortcuts for the common flows. The CLI is the real interface: `uv run llm-bonsai --help`.
CLI := uv run llm-bonsai

.PHONY: help preflight cluster up down nuke smoke ui check

help: ## List these shortcuts (a new lab: make preflight cluster up smoke)
	@grep -E '^[a-z]+:.*## ' $(MAKEFILE_LIST) | sed -E 's/:.*## /\t/' | expand -t 12

preflight: ## setup preflight: check this machine, read-only
	$(CLI) setup preflight

cluster: ## setup cluster: the lab's own minikube profile
	$(CLI) setup cluster

up: ## setup all: install the whole lab, teams included
	$(CLI) setup all

down: ## teardown: remove the lab and its data, keep the cluster
	$(CLI) teardown

nuke: ## teardown --cluster: delete the cluster too
	$(CLI) teardown --cluster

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
