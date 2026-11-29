# llm-bonsai

[![check](https://github.com/cauabernardino/llm-bonsai/actions/workflows/check.yml/badge.svg)](https://github.com/cauabernardino/llm-bonsai/actions/workflows/check.yml)

> A real GenAI platform, deliberately kept tiny. Same structure, carefully pruned to fit small machines.

llm-bonsai runs the core of a GenAI platform in a local Kubernetes cluster, with **no paid API keys**:

- an **LLM gateway** ([LiteLLM](https://docs.litellm.ai/)): one OpenAI-compatible endpoint with per-team keys, budgets, rate limits, fallbacks and caching;
- a **self-hosted model** ([Ollama](https://ollama.com/) serving `qwen2.5:1.5b` on CPU), standing in for a GPU serving stack;
- **observability and evals** ([Langfuse](https://langfuse.com/)): traces, prompt versions, datasets and scored experiment runs;
- **metrics** (optional [Prometheus](https://prometheus.io/)): the gateway's requests, spend and latency over time;
- the **state** a gateway needs to scale out: Postgres for keys, teams and spend, and Valkey (an open-source Redis fork) for shared rate limits and the cache.

Each piece is the real thing (official images and charts, real config), shrunk to one replica, small models and tight limits. One typed Python CLI, `llm-bonsai`, builds the lab (`setup`) and pokes at it (`probe`). **It's a home lab for learning, not a production setup.**

```mermaid
flowchart LR
  PY["llm-bonsai CLI / demo app"] --> LL["LiteLLM proxy (gateway)"]
  LL --> OL["Ollama: qwen2.5:1.5b (CPU)"]
  LL --> PG[("Postgres: keys, teams, spend")]
  LL --> VK[("Valkey: cache + shared limits")]
  LL -- "OpenTelemetry callback" --> LF["Langfuse"]
  PY -- "Langfuse SDK spans" --> LF
  LF --> LFS[("ClickHouse, Postgres, Valkey, S3-compatible storage")]
  PR["Prometheus (optional)"] -- "scrapes /metrics" --> LL
```

| Component | Plays the role of | Namespace |
|---|---|---|
| LiteLLM proxy | The LLM gateway: single endpoint, per-team keys, budgets and limits, fallbacks, caching | `gateway` |
| Ollama + a 1.5B model | Self-hosted model serving (vLLM/TGI on GPUs in production) | `models` |
| Postgres, Valkey | The gateway's system of record, and its shared counters and cache | `gateway` |
| Langfuse | Tracing, prompt management, datasets and evals | `observability` |
| Prometheus | Metrics scraping and queries | `observability` |

## Contents

- [Quick start](#quick-start)
- [Lab home](#lab-home)
- [Configure your lab](#configure-your-lab)
- [Memory budget](#memory-budget)
- [Run it, check it, analyze it](#run-it-check-it-analyze-it)
  - [Where to look](#where-to-look)
  - [Chat with the model](#chat-with-the-model)
  - [Talk to the gateway yourself](#talk-to-the-gateway-yourself)
  - [Metrics](#metrics)
- [How it's built](#how-its-built)
- [Repository layout](#repository-layout)
- [Troubleshooting](#troubleshooting)
- [Pinned versions](#pinned-versions)
- [Security notes](#security-notes)
- [Changelog](#changelog)
- [License](#license)

## Quick start

**Requirements.** `llm-bonsai setup preflight` checks all of these except `uv`, and exits non-zero if one fails:

| | Needs |
|---|---|
| OS and CPU | macOS or Linux, arm64 or amd64 |
| Docker | running and usable without `sudo`, with **≥ 16.5 GiB of memory** and ≥ 6 CPUs. With Docker Desktop that's Settings → Resources → Memory ≥ 17 GB, and the host keeps whatever the VM doesn't take. |
| Disk | ≥ 40 GiB free where Docker keeps its data |
| Tools | `kubectl` ≥ 1.36, `helm` ≥ 3.8, `minikube` ≥ 1.39, plus [`uv`](https://docs.astral.sh/uv/) to install the CLI |

The cluster takes 14 GiB; see the [memory budget](#memory-budget). **Tested end to end on** macOS 26 on Apple Silicon (24 GB, Docker Desktop with Docker Engine 29.9, kubectl 1.37, helm 4.3, minikube 1.39). Preflight's Linux and WSL2 rules are covered by unit tests, but nobody has run the whole lab on Linux yet; a [run report](https://github.com/cauabernardino/llm-bonsai/issues/new?template=run-report.yml) is welcome.

Install the tools, then the CLI:

```bash
brew install kubernetes-cli helm minikube uv   # macOS; on Linux use the links below
uv tool install git+https://github.com/cauabernardino/llm-bonsai   # puts `llm-bonsai` on your PATH
```

The installed CLI keeps its `.env` in `~/.config/llm-bonsai/`. To change the code or run the tests, clone the repo instead and run `uv sync`; commands then run as `uv run llm-bonsai …`, with `.env` in the checkout. The two are separate labs' credentials: see [Lab home](#lab-home) and [CONTRIBUTING.md](CONTRIBUTING.md).

On Linux: [Docker Engine](https://docs.docker.com/engine/install/), [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/), [helm](https://helm.sh/docs/intro/install/), [minikube](https://minikube.sigs.k8s.io/docs/start/) and [uv](https://docs.astral.sh/uv/getting-started/installation/). On macOS, use Homebrew's `kubectl`: the one Docker Desktop ships can be too old for the cluster.

Then build and check the lab:

```bash
llm-bonsai setup preflight   # read-only machine check, ends with a recommendation
llm-bonsai setup cluster     # its own minikube profile, llm-bonsai: 6 CPUs, 14 GiB of RAM, 40 GB of disk
llm-bonsai setup all         # Ollama, Postgres, Valkey, Langfuse (+ prerequisites), LiteLLM; ~6 min the first time
llm-bonsai setup teams       # two teams with one virtual key each, saved to .env
llm-bonsai probe smoke       # end-to-end check: chat, streaming, embeddings, model access, traces
llm-bonsai ui                # browser access until Ctrl-C; see "Where to look" below
```

`probe smoke` checks the whole path with a team key and the stock OpenAI SDK:

```
PASS  chat completion (1.5s): 'Red.' via chat-small, 42 tokens
PASS  streaming (0.3s): 3 chunks → 'Red.'
PASS  embeddings (0.3s): 768-dim vector
PASS  forbidden model (chat-broken) (0.0s): rejected with HTTP 403
PASS  traced in Langfuse (6.5s): 2 generations for smoke-7e9ba901; chat-small: 42 tokens, 0.27s, $0.0045, team tag present
PASS  failed call traced in Langfuse (4.2s): ERROR generation: litellm.APIConnectionError: …
all smoke checks passed
```

To tear down: `llm-bonsai teardown` uninstalls the lab and its data but keeps the cluster; `llm-bonsai teardown --cluster` deletes the cluster. Both ask first.

Good to know:

- **Every step is safe to re-run,** and each one can run on its own (`llm-bonsai setup --help`).
- **The lab keeps to itself.** It runs in its own minikube profile and kube context, both named `llm-bonsai`. Every command the CLI runs names that context, so your other clusters are never touched. `teardown` won't empty a namespace the lab didn't create.
- **Plain `kubectl` works too.** `setup cluster` makes `llm-bonsai` kubectl's current context, which the `kubectl` commands in these docs assume. `LLM_BONSAI_CONTEXT` points the CLI at another context, and at the minikube profile of the same name, which is the one `setup cluster` creates and `teardown --cluster` deletes.
- **Credentials are dev values in `.env`,** written once and kept on re-runs. `.env.example` lists them, and [Lab home](#lab-home) says where the file lives.

**Working in the checkout?** Prefix commands with `uv run` (`uv run llm-bonsai probe smoke`), or use the Makefile shortcuts: `make up` (`setup all`), `make bootstrap` (`setup teams`), `make smoke`, `make ui`, `make down` (`teardown`), `make nuke` (`teardown --cluster`), and `make check` for lint, types and tests.

## Lab home

The CLI ships its Helm values and manifests inside the package (`src/llm_bonsai/infra/`), so an installed `llm-bonsai` needs no checkout. Only `.env` and your optional `bonsai.toml` (see [Configure your lab](#configure-your-lab)) live outside it, in the **lab home**:

1. `$LLM_BONSAI_HOME`, if set;
2. else the checkout, when running from one with `uv run`;
3. else `~/.config/llm-bonsai/` (or `$XDG_CONFIG_HOME/llm-bonsai/`), which is where an installed CLI keeps it.

**A different lab home means a different `.env`.** New passwords for a running lab wouldn't match its databases, so `setup secrets` refuses to generate them while the lab's Secrets exist (`--force` overrides). To drive a lab you built with `uv run` from the installed CLI, run `export LLM_BONSAI_HOME=/path/to/llm-bonsai`.

## Configure your lab

Everything works without configuration. To change it, write a commented starter with every default and edit it:

```bash
llm-bonsai config init    # writes bonsai.toml in the lab home; never overwrites one
llm-bonsai config show    # the effective config: each setting, whether it comes from the file, and which step applies it
```

```toml
version = 1                 # the file's schema version; a newer llm-bonsai reads older files

[access]
domain = "localhost"        # the host name the web pages are reached on

[access.ports]              # the local ports `llm-bonsai ui` serves each page on
langfuse = 3000
gateway = 4000
prometheus = 9090
```

- **The domain must resolve to this machine.** `ui` forwards ports on loopback only, so use `localhost`, a `*.localhost` name (browsers resolve those themselves), or a name mapped to `127.0.0.1` in `/etc/hosts`. `config show` and `ui` warn when it points elsewhere. Reaching the lab from other machines is planned separately ([ADR 0001](docs/adr/0001-local-first-network-later.md)).
- **Langfuse only accepts logins on the URL it was installed with.** After changing the domain or its port, run `llm-bonsai setup langfuse`; `ui` warns until you do.
- **Reading is strict.** An unknown key or a wrong type is an error naming the file and the key, so a typo never silently falls back to a default. `config show --format toml` prints the effective config as a file in the current schema version.

## Memory budget

Measured on this stack; every container has requests and limits. The cluster gets 14 GiB, so even at its peak the lab leaves more than half of it free.

| Piece | Idle | Peak |
|---|---|---|
| LiteLLM (one pod) | ~1.2 GiB | ~1.8 GiB (peak at startup) |
| Ollama with `qwen2.5:1.5b` loaded | ~1.3 GiB | ~1.9 GiB (serving 2 requests) |
| Postgres + Valkey | ~120 MiB | ~120 MiB |
| Langfuse stack | ~1.8 GiB | more as ClickHouse fills (it's capped at 1.5 GiB of query memory) |
| Kubernetes system pods | ~0.7 GiB | ~0.7 GiB |
| cert-manager + ClickHouse operator | ~100 MiB | ~100 MiB |
| Prometheus (optional) | ~36 MiB | ~36 MiB |
| **Total** | **~5.3 GiB** | **~6.5 GiB**, plus ClickHouse's growth |

Prometheus is the only optional piece today, and `setup all` doesn't install it. The planned optional phases (vLLM, Argo CD) go first if memory gets tight.

## Run it, check it, analyze it

Each probe opens its own port-forwards, so nothing else has to be running. Each one prints which key it uses and the prompt it sends, what happened with real numbers, and a **"What you just saw"** summary that states only what this run demonstrated. Prefix each command below with `llm-bonsai`.

| Command | What it proves | Takes |
|---|---|---|
| `probe smoke` | The gateway works end to end, and both successes and failures show up in Langfuse | ~20 s |
| `probe fallback` | A dead model group answers with HTTP 200 from its fallback; only the `x-litellm-*` headers and Langfuse show the failover | seconds |
| `probe limits` | A 3/min limit returns 429; a $0.05 budget lets the crossing request through, then returns 422 | ~1.5 min |
| `probe cache` | A cache hit is dozens of times faster and costs $0; changing one parameter misses (exact-match key) | seconds |
| `probe replicas` | 2 gateway replicas without Valkey let 6 requests through a 3/min limit; with Valkey, 3 | ~2.5 min |
| `probe chaos` | Deleting the only gateway pod means a ~20 s outage, nearly all of it pod startup | ~2 min |
| `probe load` | Past `OLLAMA_NUM_PARALLEL=2`, throughput stays flat and time to first token climbs: requests queue | ~1.5 min |
| `probe app [--prompt strict] [--question "…"]` | One trace from the app down to the model: retrieval, the prompt version, the gateway's generation | seconds |
| `probe eval [--prompt strict] [--no-judge]` | The assistant scored over a dataset as one experiment run; run both prompts and compare | ~40 s |

### Where to look

`llm-bonsai ui` forwards these to your machine until Ctrl-C. The credentials are in `.env`. The URLs below are the defaults; the [lab config](#configure-your-lab) moves them. The ports are fixed, unlike the probes' tunnels: Langfuse only accepts logins on the URL it was installed with (its `NEXTAUTH_URL`).

| What | URL | Log in with |
|---|---|---|
| Langfuse | http://localhost:3000 | `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` |
| LiteLLM admin UI and API | http://localhost:4000/ui, http://localhost:4000 | user `admin`, password `LITELLM_MASTER_KEY` |
| Prometheus (if installed) | http://localhost:9090 | no login |

Things worth opening:

- **Per-team spend:** LiteLLM UI → Teams. `payments-ai` and `support-bot` each have their own budget and spend.
- **One team's traffic:** Langfuse → Tracing, filtered by the tag `user_api_key_team_alias:support-bot`. The gateway sets that tag from the key, so clients can't fake it.
- **A fallback:** after `probe fallback`, Langfuse → Tracing, filtered by the user id it prints. You'll see an `ERROR` generation for the dead backend, then the successful one, milliseconds later.
- **App and gateway in one trace:** `probe app` prints a link. The app's spans and the gateway's generation share one trace through a single `traceparent` header.
- **Prompt versions:** Langfuse → Prompts → `support-answer`: v1 `baseline`/`production` and v2 `strict`, each with the generations that used it.
- **Experiment comparison:** run `probe eval` and then `probe eval --prompt strict`. The second prints a side-by-side link.
- **Metrics:** Prometheus → Status → Targets shows the gateway pods `UP`; paste the queries from [Metrics](#metrics) into Query.

### Chat with the model

```
$ llm-bonsai chat --system "You are a concise assistant."
Model     chat-small, through the gateway as support-bot
Session   http://localhost:3000/project/llm-bonsai/sessions/chat-b3a7bb48 (`llm-bonsai ui` first)
Commands  /reset, /exit, /help

you My name is Ana and I like bonsai trees. Reply in one sentence.
model Ana enjoys cultivating bonsai trees, a fascinating hobby that involves shaping miniature trees to artful forms.
4.7s · first token 2.15s · 21 tokens

you What is my name?
model Your name is Ana.
1.0s · first token 0.40s · 6 tokens
```

Replies stream token by token. The gateway and the model are stateless, so the CLI keeps the history and resends it every turn. `/reset` (or `/clear`) drops it and the model forgets.

- Ctrl-C stops a reply; `/exit`, `/quit`, `exit` or Ctrl-D leaves.
- Anything starting with `/` is a command and never reaches the model.
- Keys you press while a reply streams aren't echoed into it; they show up at the next prompt.
- Each turn is a normal request with the support-bot key, so it counts against that team's limits and budget. The whole conversation is one **Langfuse session** (`metadata.session_id`). `--model` picks another model group.

### Talk to the gateway yourself

With `llm-bonsai ui` running in another terminal (default domain and ports):

```bash
set -a; . ~/.config/llm-bonsai/.env; set +a   # load the keys (./.env in a checkout); sourcing strips their quotes

curl localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT" -H 'Content-Type: application/json' \
  -d '{"model":"chat-small","user":"alice","metadata":{"tags":["experiment-1"]},
       "messages":[{"role":"user","content":"Tell me a joke"}]}'

curl localhost:4000/v1/models -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT"     # what this key may use
curl localhost:4000/team/list -H "Authorization: Bearer $LITELLM_MASTER_KEY"          # spend per team
curl -u "$LANGFUSE_PUBLIC_KEY:$LANGFUSE_SECRET_KEY" \
  "localhost:3000/api/public/v2/observations?type=GENERATION&userId=alice&fields=core,basic,usage,model"
```

The OpenAI `user` field becomes the Langfuse user id, which is why the last query finds `alice`. From Python it's the plain OpenAI SDK, `OpenAI(base_url="http://localhost:4000/v1", api_key=<a team key>)`, with the gateway extras in `extra_body`: `user="alice", extra_body={"metadata": {"tags": ["experiment-1"]}}`, or `extra_body={"cache": {"use-cache": True}}` to opt into the cache.

### Metrics

The gateway serves Prometheus metrics on `/metrics`, and only an admin key may read them:

```bash
curl -sL -H "Authorization: Bearer $LITELLM_MASTER_KEY" localhost:4000/metrics | grep '^litellm_'
```

For the same metrics over time, install the optional Prometheus pod with `llm-bonsai setup prometheus`, then run `llm-bonsai ui` in another terminal:

| Question | PromQL |
|---|---|
| Requests per second, by team, model and status | `sum by (team_alias, requested_model, status_code) (rate(litellm_proxy_total_requests_metric_total{route="/v1/chat/completions"}[5m]))` |
| Spend per key in the last hour (fake prices) | `sum by (api_key_alias) (increase(litellm_spend_metric_total[1h]))` |
| Fallbacks, from which model group to which | `sum by (requested_model, fallback_model) (litellm_deployment_successful_fallbacks_total)` |
| p95 end-to-end latency per model group | `histogram_quantile(0.95, sum by (le, model_group) (rate(litellm_request_total_latency_metric_bucket[5m])))` |
| How many series the gateway exports | `count({job="litellm"})` |

`rate` and `increase` only see traffic inside their window, so run `llm-bonsai probe smoke` a couple of times first. Over an idle window the quantile is `NaN`.

## How it's built

Seven phases, each adding one piece: cluster, model, gateway, tracing, probes, app tracing and evals, metrics. **[How it's built, phase by phase](docs/how-its-built.md)** shows what each one installs, real output, and the lessons, from why the node overstates its size to why model servers scale on queue depth.

## Repository layout

```
Makefile                  shortcuts for the CLI, plus `make check` (ruff, mypy and pyright strict, pytest)
src/llm_bonsai/           the package behind the `llm-bonsai` command
  infra/                  what the CLI installs (Helm values, plain manifests); ships in the wheel
  cli.py                  root command: setup / probe / ui / chat / config / teardown
  lab.py                  Lab: the clients one command uses, closed (with its port-forwards) when it ends
  config.py               where the lab is: lab home, .env (the only source of credentials), kube context, infra files
  lab_config.py           bonsai.toml: the user's lab config, read strictly and versioned
  catalog.py              namespaces, Services, model groups, teams
  models.py               shared records
  assistant.py            the demo support assistant
  chat.py                 `llm-bonsai chat`: a streamed conversation through the gateway
  report.py               output conventions every probe follows
  clients/                shell, Kube (pinned kubectl/helm), port-forward tunnels, Gateway, Langfuse
  setup/                  one module per `setup` concern: preflight, credentials, infra, teams, prometheus
  probe/                  one module per probe
tests/                    unit tests for the pure logic; no cluster needed
docs/                     how it's built phase by phase, troubleshooting, pinned versions; adr/ for decisions
AGENTS.md                 context for coding agents
GLOSSARY.md               the project's vocabulary
```

No Bitnami images or charts are used anywhere: Bitnami changed its free catalog in 2025, and old references break. Postgres and Valkey use the official images with plain manifests.

## Troubleshooting

Something broke? **[Troubleshooting](docs/troubleshooting.md)** lists the known symptoms, their causes and fixes: crash loops, OOM kills, port-forwards, Helm conflicts, stale volumes and more.

## Pinned versions

Every chart, image and tool version the lab uses is pinned: see **[Pinned versions](docs/pinned-versions.md)**.

## Security notes

All credentials are random, dev-only values in a gitignored `.env`. Nothing listens beyond `localhost`: access goes only through `kubectl port-forward`, opened per command. The gateway's Valkey runs without auth inside the cluster. No real provider keys are needed or used; a cloud model would only ever appear as a commented-out entry in `src/llm_bonsai/infra/litellm/values.yaml`, reading its key from the environment.

## Changelog

Each version's changes are on the [Releases](https://github.com/cauabernardino/llm-bonsai/releases) page.

## License

[Apache License 2.0](LICENSE). Use, change and share it as you like, including commercially. If you redistribute it or something built on it, keep the [NOTICE](NOTICE) file with it, which credits the original project, and mark the files you changed.
