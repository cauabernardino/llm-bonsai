# llm-bonsai

[![check](https://github.com/cauabernardino/llm-bonsai/actions/workflows/check.yml/badge.svg)](https://github.com/cauabernardino/llm-bonsai/actions/workflows/check.yml)

> A real GenAI platform, deliberately kept tiny. Same structure, carefully pruned to fit small machines.

llm-bonsai runs the core of a GenAI platform on your laptop, in a local Kubernetes cluster, with **no paid API keys**. Every piece is the real thing (official images and charts, real config), shrunk to one replica, small models and tight limits. One CLI, `llm-bonsai`, builds the lab and pokes at it, explaining what each run showed. It's a home lab for learning, not a production setup.

| Component | Plays the role of | Namespace |
|---|---|---|
| [LiteLLM](https://docs.litellm.ai/) | The LLM gateway: one OpenAI-compatible endpoint, per-team keys, budgets, rate limits, fallbacks, caching | `gateway` |
| Postgres, [Valkey](https://valkey.io/) | The gateway's system of record (keys, teams, spend), and its shared counters and cache | `gateway` |
| [Ollama](https://ollama.com/) with `qwen2.5:1.5b` | Self-hosted model serving, on CPU (vLLM on GPUs in production) | `models` |
| [Langfuse](https://langfuse.com/) | Tracing, prompt versions, datasets and scored experiments | `observability` |
| [Prometheus](https://prometheus.io/) (optional) | The gateway's requests, spend and latency over time | `observability` |

```mermaid
flowchart LR
  PY["llm-bonsai CLI / demo app"] --> LL["LiteLLM (gateway)"]
  LL --> OL["Ollama: qwen2.5:1.5b (CPU)"]
  LL --> PG[("Postgres: keys, teams, spend")]
  LL --> VK[("Valkey: cache + shared limits")]
  LL -- "OpenTelemetry" --> LF["Langfuse"]
  PY -- "Langfuse SDK spans" --> LF
  PR["Prometheus (optional)"] -- "scrapes /metrics" --> LL
```

## Quick start

You need macOS or Linux (arm64 or amd64), Docker with **at least 16.5 GiB of memory** and 6 CPUs, 40 GiB of free disk, and `kubectl` ≥ 1.36, `helm` ≥ 3.8, `minikube` ≥ 1.39 and [`uv`](https://docs.astral.sh/uv/). `setup preflight` checks all of it and tells you what to fix.

```bash
brew install kubernetes-cli helm minikube uv                       # on Linux, see the note below
uv tool install git+https://github.com/cauabernardino/llm-bonsai   # puts `llm-bonsai` on your PATH

llm-bonsai setup preflight   # read-only machine check
llm-bonsai setup cluster     # a minikube profile of its own: 6 CPUs, 14 GiB, 40 GB
llm-bonsai setup all         # Ollama, Postgres, Valkey, Langfuse, LiteLLM: ~6 min the first time
llm-bonsai setup teams       # two teams with one key each, saved to .env
llm-bonsai probe smoke       # end-to-end check
```

```
PASS  chat completion (1.5s): 'Red.' via chat-small, 42 tokens
PASS  streaming (0.3s): 3 chunks → 'Red.'
PASS  embeddings (0.3s): 768-dim vector
PASS  forbidden model (chat-broken) (0.0s): rejected with HTTP 403
PASS  traced in Langfuse (6.5s): 2 generations for smoke-7e9ba901; chat-small: 42 tokens, 0.27s, $0.0045, team tag present
PASS  failed call traced in Langfuse (4.2s): ERROR generation: litellm.APIConnectionError: …
all smoke checks passed
```

Every step is safe to re-run. When you're done, `llm-bonsai teardown` removes the lab but keeps the cluster, and `teardown --cluster` deletes the cluster too. Both ask first.

- **On Linux:** install [Docker Engine](https://docs.docker.com/engine/install/), [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/), [helm](https://helm.sh/docs/intro/install/), [minikube](https://minikube.sigs.k8s.io/docs/start/) and [uv](https://docs.astral.sh/uv/getting-started/installation/). Preflight's Linux rules are unit-tested, but nobody has run the whole lab on Linux yet; a [run report](https://github.com/cauabernardino/llm-bonsai/issues/new?template=run-report.yml) is welcome.
- **On macOS:** use Homebrew's `kubectl`; the one Docker Desktop ships can be too old. Tested end to end on Apple Silicon with 24 GB.
- **Your other clusters are safe.** The lab has its own kube context, and every command names it. [Configuration](docs/configuration.md) covers that, where the credentials live, and how to change the domain and ports.

## What to try

Each probe opens its own connections, so nothing else needs to run. Each one prints the key and prompt it uses, what happened with real numbers, and a **"What you just saw"** summary of only what that run showed.

| `llm-bonsai …` | What you'll see | Takes |
|---|---|---|
| `probe fallback` | A dead model group still answers HTTP 200, from its fallback; only headers and Langfuse show the failover | seconds |
| `probe limits` | A 3/min limit returns 429; a budget lets the crossing request through, then returns 422 | ~1.5 min |
| `probe cache` | A cache hit is dozens of times faster and costs $0; change one parameter and it misses | seconds |
| `probe replicas` | Two gateway replicas without Valkey let 6 requests through a 3/min limit; with Valkey, 3 | ~2.5 min |
| `probe chaos` | Deleting the only gateway pod costs a ~20 s outage, nearly all of it pod startup | ~2 min |
| `probe load` | Past the model server's parallelism, throughput stays flat and time to first token climbs | ~1.5 min |
| `probe app` | One trace from the app down to the model: retrieval, prompt version, the gateway's call | seconds |
| `probe eval` | The assistant scored over a dataset; run it with `--prompt strict` too, and compare | ~40 s |
| `chat` | A streamed conversation with the model, as one Langfuse session | |

## Where to look

`llm-bonsai ui` opens the web pages until Ctrl-C. The passwords are in `.env`.

| Page | URL | Log in with |
|---|---|---|
| Langfuse | http://localhost:3000 | `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` |
| LiteLLM | http://localhost:4000/ui | `admin` / `LITELLM_MASTER_KEY` |
| Prometheus (if installed) | http://localhost:9090 | |

A short tour:

1. **Spend per team:** LiteLLM → Teams. `payments-ai` and `support-bot` each have a budget and their spend.
2. **One team's traffic:** Langfuse → Tracing, filter by tag `user_api_key_team_alias:support-bot`. The gateway sets it from the key, so clients can't fake it.
3. **A fallback:** after `probe fallback`, filter Tracing by the user id it prints: an `ERROR` generation for the dead backend, then the one that succeeded, milliseconds later.
4. **App and gateway in one trace:** follow the link `probe app` prints. Its spans and the gateway's call share a trace through one `traceparent` header.
5. **Prompt versions and experiments:** Langfuse → Prompts → `support-answer`, then the side-by-side link from the second `probe eval`.

## Learn more

- [How it's built](docs/how-its-built.md): phase by phase, with real output and the lessons, from why the node overstates its size to why model servers scale on queue depth.
- [Using the lab yourself](docs/using-the-lab.md): `chat`, `curl` and the OpenAI SDK against the gateway, and PromQL for its metrics.
- [Configuration](docs/configuration.md): the lab home, `bonsai.toml` (domain and ports), and how the lab stays in its own cluster.
- [Memory budget](docs/memory.md): what each piece uses, idle and at peak.
- [Troubleshooting](docs/troubleshooting.md): known symptoms, causes and fixes.
- [Pinned versions](docs/pinned-versions.md): every chart, image and tool version.
- [Contributing](CONTRIBUTING.md): the dev loop, the ground rules and the repository layout. [Releases](https://github.com/cauabernardino/llm-bonsai/releases) has the changelog.

## Security

All credentials are random, dev-only values in a gitignored `.env`, and no real provider keys are ever needed. Nothing listens beyond this machine: the web pages are reached only through `kubectl port-forward` on loopback. Inside the cluster, the gateway's Valkey runs without auth.

## License

[Apache License 2.0](LICENSE). Use, change and share it as you like, including commercially. If you redistribute it or something built on it, keep the [NOTICE](NOTICE) file, which credits the original project, and mark the files you changed.
