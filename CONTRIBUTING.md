# Contributing

Issues and pull requests are welcome. For anything larger than a fix, open an issue first so we can agree on the shape.

## Dev loop

```bash
git clone https://github.com/cauabernardino/llm-bonsai && cd llm-bonsai
uv sync                      # Python 3.12+, dev tools included
make check                   # ruff, mypy and pyright (strict), pytest: what CI runs (CI also runs `uv build`)
                             # pytest runs the tests in a random order (pytest-randomly); its header prints
                             # the seed, and `uv run pytest --randomly-seed=N` replays that order
uv run llm-bonsai --help     # the CLI from your checkout; it uses the lab home (below)
make infra                   # renders what `apply` installs and validates it with kubeconform: needs helm,
                             # kubeconform and the network, and CI runs it too
```

`make check` needs no cluster: the tests cover the pure logic (parsers, takeaways, preflight rules, argv building) against fakes. Anything that talks to the platform is checked by running it: `uv run llm-bonsai probe smoke` is the end-to-end test. Say in the PR which probes you ran, and on what machine.

In a checkout, commands run as `uv run llm-bonsai …`. They use the same [lab home](docs/configuration.md#lab-home) as an installed CLI, `~/.config/llm-bonsai`, unless you point `LLM_BONSAI_HOME` elsewhere. For a platform of its own while developing, `export LLM_BONSAI_HOME=$PWD`: the checkout's `bonsai.toml`, `evals/`, `ca.crt` and `kubeconfig` are git-ignored. The credentials are in the dev cluster. The tests never touch a lab home: `tests/conftest.py` gives each one an empty folder. The Makefile has shortcuts (`make` lists them): `make up` (`apply`), `make smoke`, `make ui`, `make down` (`teardown`), `make nuke` (`host down`).

Working with a coding agent? [AGENTS.md](AGENTS.md) gives it the rules, how to verify a change, and the gotchas. [GLOSSARY.md](GLOSSARY.md) is the vocabulary for code, output and docs.

## Ground rules

A PR that breaks one of these needs to say why.

- **Never need a paid API key.** Everything runs on local models by default, and every probe works without a provider. A provider's model group is the user's choice, with their own key ([ADR 0004](docs/adr/0004-your-own-provider.md)); no default, probe team or test may depend on one.
- **No Bitnami images or charts.** Use official images, with plain manifests when there's no official chart.
- **One replica of everything, small models, tight limits.** Probes that need more (like `probe replicas`) scale up and put things back.
- **Stay inside the memory budget.** The cluster gets 14 GiB. A new piece needs requests and limits, and its measured RAM goes in the [memory budget](docs/memory.md) table.
- **Pin every version.** No `latest`, no floating chart versions.
- **Teach.** Output says what happened, with real numbers, and only claims what that run showed.

## Where things live

- **Chart versions and the Kubernetes version:** `src/llm_bonsai/core/install/infra.py`. Images installed by a chart follow its version; the first line of each values file records which.
- **Images of the plain manifests** (Postgres, Valkey, Prometheus): the manifests under `src/llm_bonsai/infra/`, and `probe replicas`' curl client in `core/probes/replicas.py`. Each is pinned by tag and digest, `image:tag@sha256:…`, so a re-pushed tag can't change what runs. The digest is the multi-arch index's, which serves both arm64 and amd64: `docker buildx imagetools inspect image:tag` prints it.
- **Tool floors and host requirements:** `src/llm_bonsai/core/install/preflight.py`. The kubectl floor follows the Kubernetes version.
- **Python dependencies:** `pyproject.toml` sets the ranges, `uv.lock` pins them. Run `uv lock` after changing them; CI fails on a stale lock. Each range stops below the next breaking release, because `uv tool install` ignores the lock and the caps are all an installed CLI gets. Dependabot widens them monthly.

Renovate proposes the bumps monthly (`.github/renovate.json5`): the charts, the images, Kubernetes patches and the tools CI downloads. Each version lives in the code, the first line of its values file and its row in [Pinned versions](docs/pinned-versions.md), and one PR changes all three. `tests/test_docs.py` checks that they agree and keeps them in the form Renovate matches. Two things it can't do: the app version a chart ships (beside the chart's, in the values file and the table) needs a hand, and a Kubernetes minor needs a newer minikube, so it's yours to do. CI renders every chart with its values (`make infra`), which catches a values key a chart no longer has only if the schema rejects it: on a live platform, `apply` and `probe smoke` remain the test.

A security fix waits for the monthly run too: Renovate's security updates need an advisory for the package it tracks, and a chart or an image has none. To get the newest version at once, tick its box in the repository's Dependency Dashboard issue. To get the smallest version with the fix, bump it by hand.

When you bump a version by hand, change the same three places, and, for Kubernetes or a tool floor, the requirements in the README's quick start and in [Installing](docs/install.md#what-each-machine-needs).

The default model groups and the lab config's schema are in `src/llm_bonsai/config/lab_config.py`; the gateway's model list and Ollama's pull list are generated from them (`core/install/infra.py`). The probe teams, their limits and `chat-broken` are in `src/llm_bonsai/catalog.py`; `core/teams.py` turns them and the lab config's teams into what the gateway should have.

## Repository layout

```
Makefile                  shortcuts for the CLI, plus `make check` and `make infra`
scripts/check_infra.py    renders the charts and manifests for kubeconform, without a cluster
src/llm_bonsai/           the package behind the `llm-bonsai` command
  infra/                  what the CLI installs (Helm values, plain manifests); ships in the wheel
  cli.py                  the root app: registers every command, turns failures into messages
  catalog.py              namespaces, Services, components, the probe teams and chat-broken
  report.py               output conventions every probe follows
  errors.py               LabError, the expected failure every layer raises
  config/                 location (lab home, kube context, infra files), env (credentials as a .env
                          file: backups and imports), lab_config (bonsai.toml), host_config (host.toml, and what the lab
                          host records in the cluster), access (the URLs, from both), toml_file (strict,
                          versioned TOML, shared with eval suites)
  models/                 records, one module per context: base, lab, kube, gateway, usage, langfuse
  clients/                shell, Kube (pinned kubectl/helm), port-forward tunnels, Gateway, Langfuse, Ollama, and
                          Lab: the clients one command uses, closed (with its port-forwards) when it ends
  core/                   the domains, free of the CLI: chat, connect, status, logs, debug, usage, teams, pages, ollama, assistant,
                          remote (where the platform runs, and the lab host over SSH), workstations (`join`: certificates of their own),
                          apply (which steps a lab config change needs)
    install/              host checks, cluster, secrets, Helm releases, the ingress, the Prometheus scrape key,
                          applied (what each step last applied, recorded in the cluster)
    evals/                eval suites: the file schema, scorers, runs; `probe eval` is a built-in suite
    probes/               one module per probe
  commands/               the CLI layer: one module per command or group
tests/                    unit tests for the pure logic; no cluster needed
docs/                     the guides linked from the README; adr/ for decisions
AGENTS.md                 context for coding agents
GLOSSARY.md               the project's vocabulary
```

## Adding a probe

1. Add a module under `src/llm_bonsai/core/probes/` with a `run(lab: Lab)` function.
2. Get clients from `lab`, never build your own. That way port-forwards close when the command ends.
3. Follow the conventions in `report.py`. `probe smoke`, a pass/fail check, is the one exception.
   - `report.header` names the key and the prompt.
   - Tables show what happened.
   - `report.summary` ends the probe with "What you just saw", plus at most one `not_shown=` point.
4. Build the bullets in a pure function (`takeaways(...)` in most probes) and test it in `tests/test_takeaways.py`. Include the branch where the platform misbehaves.
5. Register the command in `src/llm_bonsai/commands/probe.py` and in the command tree in `tests/test_cli.py`.
6. Add a row to the probe table in the README.

## Code and commits

- Type everything. `make check` runs both mypy and pyright in strict mode.
- Comments explain why, not what. Leave out notes about how the code came to be.
- Commits get a title that says what changed and a short body that says why. One concern per commit. Pull requests are squash-merged, so the PR title becomes the commit title.

## Releasing

For maintainers. Releases are cut by hand, whenever there's something worth shipping. The commit titles since the last tag become the release notes, and the [Releases](https://github.com/cauabernardino/llm-bonsai/releases) page is the changelog.

1. Open a pull request that bumps the version: `uv version --bump minor` (or `patch`, `major`) updates `pyproject.toml` and `uv.lock`. Title it `Release X.Y.Z`.
2. Once it's merged, tag the merge commit and push only the tag:

   ```bash
   git switch main && git pull
   git tag "v$(uv version --short)"
   git push origin "v$(uv version --short)"   # the release workflow checks, builds and publishes
   ```

The workflow checks and builds the package, installs the wheel on its own to run it, publishes it to PyPI, then creates the GitHub Release with `SHA256SUMS` and build provenance. PyPI takes it through Trusted Publishing, so no token is stored anywhere. That needs, once: the repository's `pypi` environment (Settings → Environments), whose deployment rule allows the tags `v*` (ref type **Tag**: a branch rule never matches a tag, and the publish is refused before it starts), and on PyPI a trusted publisher for the project `llm-bonsai`, repository `cauabernardino/llm-bonsai`, workflow `release.yml`, environment `pypi`.

The workflow refuses a tag that isn't on `main` or doesn't match the version in `pyproject.toml`. If it fails before PyPI, fix the cause through a pull request, then move the tag to the new commit: `git push origin :refs/tags/vX.Y.Z`, tag again and push. Once PyPI has the package, it never takes that version again: rerun the failed jobs (the upload skips what PyPI already has), or release the fix as the next patch version.

Between releases, a checkout reports the last release's version while it carries newer charts. `apply` from a checkout stamps the platform with that version, so an installed CLI of the same version isn't refused: apply from a checkout only on a platform you'll keep driving from one.

Before 1.0, a minor bump may break things. When one does, add a line saying so to its release notes (`gh release edit` or the Releases page).
