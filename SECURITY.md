# Security

## Reporting a vulnerability

Report it privately, through **Report a vulnerability** on the repository's [Security tab](https://github.com/cauabernardino/llm-bonsai/security), not in a public issue. Say what you found, how to reproduce it, and which version of llm-bonsai it affects (`llm-bonsai --version`). The fix goes out in a release.

## What's supported

The latest release only. The lab host and every workstation run the same version ([ADR 0005](docs/adr/0005-the-lab-host-over-ssh.md)), so a fix reaches the whole platform with `uv tool upgrade llm-bonsai` on the workstation and `llm-bonsai host upgrade`.

## What's in scope

llm-bonsai is a home platform for exploring, not a hosted service. In scope:

- the CLI: how it handles credentials, keys and the kubeconfig, and what it runs on the lab host over SSH;
- what `apply` installs: the manifests, the values it passes to each chart, the network policies and the ingress;
- the release: the wheel on PyPI, its provenance, and the workflows that build it.

A vulnerability in LiteLLM, Langfuse, Ollama or another component belongs to that project. If llm-bonsai pins an affected version, open an issue or pull request to bump it.

Securing the lab host's operating system is yours to do: [Hardening the lab host](docs/hardening.md) shows how.

## How the repository is checked

- **Dependencies:** pip-audit checks `uv.lock` against known vulnerabilities, and zizmor audits the GitHub workflows. Both run on every change and weekly (`.github/workflows/security.yml`).
- **Updates:** Dependabot bumps the actions and Python dependencies, and Renovate bumps the charts, images and Kubernetes. Both wait a week after a release before proposing it.
- **Pins:** the actions are pinned by commit, and the plain manifests' images by digest.
- **Rendering:** CI renders what `apply` installs and validates it against Kubernetes' schemas (`make infra`).
