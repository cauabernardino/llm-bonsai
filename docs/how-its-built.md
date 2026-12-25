# How it's built, phase by phase

The platform was built in phases. Each one adds a piece of a real GenAI platform. This page explains what each phase installs, shows abridged output from real runs, and lists what's worth knowing. Your timings will differ.

The commands are the ones each phase used. Since 0.4, `apply` runs what the `setup <step>` commands did (`apply --only <step>` for one of them), `host check` and `host up` replace `setup preflight` and `setup cluster`, `host down` replaces `teardown --cluster`, and `[prometheus] enabled = true` in the lab config replaces `setup prometheus`.

| Phase | What it adds | Status |
|---|---|---|
| [0](#phase-0-preflight-and-a-local-cluster) | Preflight and a local cluster | ✅ |
| [1](#phase-1-a-local-model-with-ollama) | A local model with Ollama | ✅ |
| [2](#phase-2-the-litellm-gateway) | The LiteLLM gateway, with Postgres, Valkey, teams and keys | ✅ |
| [3](#phase-3-langfuse-tracing-the-gateway) | Langfuse, tracing every gateway request | ✅ |
| [4](#phase-4-gateway-probes) | Probes: fallback, limits, cache, replicas, chaos, load | ✅ |
| 4b | The tooling packaged as the `llm-bonsai` CLI | ✅ |
| [5](#phase-5-app-tracing-and-a-mini-eval) | App tracing, prompt versions and a small eval | ✅ |
| [6](#phase-6-gateway-metrics) | Gateway metrics and an optional Prometheus | ✅ |
| [7](#phase-7-making-it-yours-namespaces-and-the-lab-config) | Namespaces per role, and the lab config: your domain, models and teams | ✅ |
| [8](#phase-8-reading-the-platform-status-and-usage) | `status` for the pods, `usage` for requests and spend | ✅ |
| [9](#phase-9-your-own-eval-suites) | Eval suites: your own cases, prompts and scorers | ✅ |
| [10](#phase-10-reaching-the-platform-from-other-machines) | Network exposure: an ingress with TLS and logins, and managing the platform from another machine | ✅ |
| [11](#phase-11-closing-what-doesnt-need-to-be-open) | Network policies, the LiteLLM UI's own login, a hidden API map, images by digest | ✅ |
| [12](#phase-12-your-own-providers-models) | Your own provider's models, with real prices | ✅ |
| 13 | vLLM on CPU (optional) | planned |
| 14 | Argo CD (optional) | planned |
| — | Linux | run end to end on Debian 13 (amd64, 16 GB) as a lab host with network exposure; WSL2 not yet |

[At scale](at-scale.md) says what each piece would change on a bigger platform.

## The path of one request

Everything below hangs off this path. A chat request from any client (the probes, `chat`, the support assistant, your own code) goes through the gateway, and the gateway alone talks to the model:

```mermaid
sequenceDiagram
  participant C as Client
  participant G as Gateway (LiteLLM)
  participant V as Valkey
  participant O as Ollama
  participant P as Postgres
  participant L as Langfuse
  C->>G: POST /v1/chat/completions, with a key
  G->>G: key → team: may it use this model group? budget left?
  G->>V: count it against the rate limits, shared by every replica
  G->>O: the model group's backend, or its fallback group if that fails
  O-->>G: the answer, token by token
  G-->>C: the answer, plus x-litellm-* headers
  G-)L: a trace over OpenTelemetry, tagged with the team
  G-)P: spend, written in batches a few seconds later
```

The last two arrows happen after the answer, which is why Langfuse and spend lag a few seconds. Batched spend is also why rate limits are counted in Valkey rather than Postgres. Phase 2 builds the gateway, phase 3 the tracing, and phase 4 pokes at every step.

## Phase 0: Preflight and a local cluster

`setup preflight` only reads; it changes nothing. It checks your machine against the [requirements](../README.md#quick-start) and prints a fix for anything that fails. On macOS the fix is usually a Docker Desktop setting. On Linux it's `systemctl` or the `docker` group. It also shows your CPU, whether the platform's cluster exists yet, and whether the CPU has bf16, which the optional vLLM phase wants. If [OrbStack](https://orbstack.dev/) is installed, it mentions it as a lighter option.

`setup cluster` starts minikube in its own profile, `llm-bonsai`. That's Kubernetes 1.37 on the Docker driver, with 6 CPUs, 14 GiB of RAM and 40 GB of disk, plus metrics-server for `kubectl top`.

- **The node overstates its size.** It reports all of Docker's CPUs and memory as its capacity, not minikube's real 6 CPUs and 14 GiB. So the scheduler happily overcommits. When memory runs out, processes get OOM-killed inside the node instead of pods being evicted cleanly. Honest requests and limits, plus an eye on `kubectl top`, are the only defence.
- **The CPU model matters later.** vLLM on CPU wants bf16 (bfloat16, a 16-bit number format with hardware support). Apple M2 and newer have it, M1 doesn't. On x86 it takes AVX-512 BF16 or AMX.

## Phase 1: A local model with Ollama

The [otwld/ollama](https://github.com/otwld/ollama-helm) chart installs Ollama in the `models` namespace. By default it runs `qwen2.5:1.5b` for chat and `nomic-embed-text` for embeddings, on a 5 GiB volume, capped at 3 CPUs and 2.5 GiB; [the lab config](configuration.md#models) changes the models and the memory. The models download in a `postStart` hook, and the pod only turns Ready once they're on disk.

Clients normally go through the gateway. To talk to Ollama directly:

```bash
kubectl -n models port-forward svc/ollama 11434:11434   # then: curl localhost:11434/api/tags
kubectl -n models exec -it deploy/ollama -- ollama run qwen2.5:1.5b
```

- **CPU, unless the lab host has an NVIDIA GPU.** On a Mac the model runs inside Docker's Linux VM, which can't see Apple's GPU. Ollama decides how much it can load from its container's memory limit, not from the node's. Phase 27 added `gpus = "nvidia"` in `host.toml` ([an NVIDIA GPU](install.md#an-nvidia-gpu)): on a notebook's 2 GiB MX330, prompts are read three times faster and answers written no faster, since writing is bound by memory bandwidth. Ollama 0.40 also refused that Pascal card on Debian 13's driver 550, asking for 570, which Debian doesn't package: the driver had to come from NVIDIA's 580 branch, Pascal's last.
- **Two requests at a time** (`OLLAMA_NUM_PARALLEL=2`). The rest wait in a queue, which is what `probe load` shows.
- **The model stays loaded** for 24 hours (`OLLAMA_KEEP_ALIVE=24h`), so cold starts don't skew latency.
- **Memory grows with context and parallel requests.** The context window defaults to 4096 tokens on CPU. Serving two requests takes more than idling with the model loaded; the [memory budget](memory.md) has both.

## Phase 2: The LiteLLM gateway

The gateway is the single front door: one OpenAI-compatible endpoint, with keys, budgets and limits per team. It needs Postgres for its records (keys, teams, spend) and Valkey for counters shared between replicas. Both run from official images with plain manifests (`setup postgres`, `setup valkey`). LiteLLM uses its official chart in **monolith mode**: one pod serves the API, the management API and the UI. The chart's default, three Deployments at 4 GiB each, wouldn't fit.

The default model groups ([yours can differ](configuration.md#models)):

| Model name | Backed by | What it's for |
|---|---|---|
| `chat-small` | `qwen2.5:1.5b` | the working chat model, with **fake prices** so budgets can run out |
| `chat-broken` | a host that doesn't exist (5 s timeout, no retries) | always there: shows the fallback to the default chat group |
| `embed` | `nomic-embed-text` | embeddings |

The probe teams, whose models follow the default chat and embedding groups:

| Team (`setup teams`) | Allowed models | Limits |
|---|---|---|
| `payments-ai` | `chat-small`, `chat-broken` | 3 requests/min, $1000 budget |
| `support-bot` | `chat-small`, `embed` | 600 requests/min, $1000 budget |

`setup teams` saves the team keys to the platform's [credentials](configuration.md#credentials) as `LITELLM_KEY_PAYMENTS_AI` and `LITELLM_KEY_SUPPORT_BOT`. Running it again keeps keys that still work, and applies any limit you changed in `probe_teams` (`src/llm_bonsai/catalog.py`). The budgets are generous on purpose: probes that need to run out of budget make throwaway keys. Unlike your own [teams](configuration.md#teams), whose limits belong to the team and are shared by all its keys, a probe team's limits sit on its team key, so those throwaway keys aren't held to them.

- **Local models cost $0**, so `chat-small` carries made-up prices (about $0.005 per short chat). Otherwise no budget could ever run out.
- **Spend shows up a few seconds late.** It's written to Postgres in batches.
- **Unsupported parameters are dropped** (`drop_params: true`). The OpenAI SDK sends `encoding_format=base64` with embeddings, and Ollama rejects it. Dropping it lets the stock SDK work unchanged. The catch: any other parameter Ollama doesn't support also disappears without a warning.
- **The chart ships no database.** It passes `DATABASE_*` variables and the image builds the URL from them. Migrations run as a pre-install Job, so Postgres has to be up first; `setup all` installs things in that order.
- **Worth a look for production:** the chart's in-pod PgBouncer, a `collector` sidecar for spend accounting, the `/health/drain` preStop hook, and autoscaling on requests or tokens per second.

## Phase 3: Langfuse, tracing the gateway

Langfuse records every request the gateway handles, failures included. Later phases add the app's own steps, prompt versions and evals. Langfuse stores traces in ClickHouse, which it gets from the official ClickHouse operator, and the operator needs cert-manager. So those two go in first, cluster-wide, then Langfuse v4 lands in the `observability` namespace. Each of its stores is sized down from the production defaults:

| Store | Holds |
|---|---|
| ClickHouse, plus Keeper (needed even with one replica) | traces, observations, scores |
| Postgres | users, projects, API keys, prompts, datasets |
| Valkey | job queues between `langfuse-web` and `langfuse-worker` |
| SeaweedFS | S3-compatible storage for raw events and media |

On first start, Langfuse's headless init (`LANGFUSE_INIT_*` in its values) creates the organisation, the `llm-bonsai` project, its API keys and an admin user, taking the keys and the admin's login from the platform's credentials. Nobody has to click through a setup screen. The gateway sends its traces with LiteLLM's `langfuse_otel` callback.

- **Use `langfuse_otel`, not the classic `langfuse` callback.** Langfuse v4 turned off the old ingestion API, so the classic callback silently logs nothing.
- **The gateway sets the team tags** (`langfuse_default_tags`). Clients can add their own tags but can't remove or fake these. That's what makes per-team views trustworthy.
- **Failures are traced; refused requests aren't.** A 403 for a forbidden model never reaches the callback. The gateway's logs and spend tables cover those.
- **Read observations, not traces.** In v4, `GET /api/public/traces` answers "not available in v4 events_only mode"; use `/api/public/v2/observations`. Its `tags` filter is silently ignored, so the probes find their traces by a unique user id instead.
- **ClickHouse caps itself below its container limit:** 1.5 GiB (`max_server_memory_usage`) under 2.5 GiB. Under pressure it refuses a query instead of being OOM-killed. The cap covers only ClickHouse's own allocations; its container also carries page cache and kernel memory, so it idles well above that cap ([memory budget](memory.md) has the figures).
- **Two Valkeys, two policies.** Langfuse's must never evict, because it holds job queues. The gateway's evicts the least recently used keys (`allkeys-lru`), because it only holds a cache and counters.
- **A few restarts on first boot are normal.** `langfuse-web` and ClickHouse restart while the operator and Keeper come up, and settle within a minute or two.

## Phase 4: Gateway probes

This phase points the gateway at Valkey (`redis.host`), so replicas share rate-limit and spend counters. It also adds a response cache, **off unless a request asks for it** (`cache_params.mode: default_off`; ask with `"cache": {"use-cache": true}`).

Why opt-in: with the cache always on, the limit, budget and load probes would measure the cache, and cached answers cost $0, so no budget could run out. The fallback, limits and replicas probes use throwaway keys, so re-running them never uses up the team keys.

### Fallback

```
Requested model chat-broken → HTTP 200 in 5.95s
 x-litellm-model-group           chat-small
 x-litellm-attempted-fallbacks   1
Langfuse, user fallback-b617c376
  start      took   outcome   backend
  +0 ms     10 ms   ERROR     does-not-exist.models.svc.cluster.local:1234 [Name or service not known]
 +30 ms   5835 ms   ok        ollama_chat/qwen2.5:1.5b
```

- **The client just sees a 200.** Only the `x-litellm-*` headers and Langfuse show the failover. Langfuse records the backend, not the model group (`chat-broken`), so the dead host is how you spot it.
- **A hanging backend costs more than a dead one.** This one failed in 10 ms on DNS. One that hangs costs up to `timeout × (1 + num_retries)` before the fallback starts, hence `timeout: 5` and `num_retries: 0`.
- **Callers can't force a failover.** LiteLLM 1.112 answers 400 to `mock_testing_fallbacks` unless an admin enables `general_settings.dangerously_allow_mock_testing_request_params`.

### Limits and budgets

```
Part 1: rate limit, 10 requests in a row
  #1–#3  HTTP 200
  #4     HTTP 429  retry-after: 60
  → 3 of 10 allowed
Part 2: budget $0.05
  #1  HTTP 200  $0.0096 → $0.0522  ← crossed $0.05, still allowed
  #2  HTTP 422  Budget has been exceeded
Spend in Postgres (/v2/key/info) right now: $0.0096
```

- **429 means slow down; 422 means stop.** Retrying a rate limit works once the window passes. Retrying a budget refusal won't help until someone raises the budget.
- **The request that crosses the budget still succeeds.** Budgets are checked before a request and charged after it. Cap `max_tokens` or leave headroom. Concurrent requests near the limit weren't tested.
- **Postgres lags behind.** The gateway enforces limits from its own counters in Valkey. The UI and `/v2/key/info` read Postgres, which gets the batched writes later.

### Cache

```
 #   request                      took   cache      cost
 1   opt in                    1654 ms   miss    $0.0091
 2   opt in, same as #1          19 ms   HIT     $0.0000
 3   opt in, temperature=0.1   1416 ms   miss    $0.0085
 4   no opt-in                 1495 ms   off     $0.0081
```

The cache key covers the model, the messages *and* every parameter: changing only the temperature misses. It also covers the caller (since LiteLLM 1.112.8): the same request with another key misses. This is exact-match caching. #4 didn't ask for the cache, so the model ran again and wrote a different answer.

### Replicas: why shared state matters

```
Scenario 1: 2 replicas, no Valkey → 6 × HTTP 200, 10 × HTTP 429
    pod d2jmp: 3 × 200 · pod n7bk7: 3 × 200
Scenario 2: 2 replicas, Valkey    → 3 × HTTP 200, 13 × HTTP 429
    pod q6c7d: 1 × 200 · pod z6q44: 2 × 200
```

Without shared state, each pod enforces the limit on its own, so two replicas let twice as much through. The requests come from a pod inside the cluster, because `kubectl port-forward svc/…` sticks to one pod and would hide the load balancing. The probe redeploys the gateway three times and goes back to one replica at the end, even if a step fails (`--keep-replicas` leaves two).

### Chaos: deleting the gateway pod

```
t= 15.1s  deleted pod litellm-6448bb6878-f2zmb
t= 36.0s  replacement pod Ready
Outage: 20.3s, nearly all of it waiting for the replacement pod
```

With one replica, losing the pod means a full outage. Streams already in flight may finish, because the server drains on SIGTERM, or get cut off; the probe tells you which happened. New requests hang or fail. With two or more replicas, new connections go to the survivor. In production, add a PodDisruptionBudget and the `/health/drain` preStop hook.

### Load: requests queue

```
 conc   reqs   req/s   p50 lat   p95 lat   p50 ttft   p95 ttft   errors
    1      5    0.24     4.20s     5.22s      0.11s      0.22s   0
    2      6    0.28     7.05s     7.97s      0.30s      0.40s   0
    4     10    0.31    12.18s    13.21s      5.98s      7.75s   0
    8     13    0.24    24.50s    36.07s     16.85s     23.74s   0
```

- **From 1 to 2 requests at once,** time to first token stays low, since Ollama has two slots. But both requests share the CPU, so throughput rises only ~17%.
- **From 2 to 8,** throughput stays flat while time to first token climbs. The extra requests are waiting, not computing.
- **So scale model servers on queue depth, not CPU.** The CPU looks equally busy at 2 and at 8. vLLM exposes `num_requests_waiting` for exactly this.

The defaults are `--concurrency 1,2,4,8 --duration 20 --max-tokens 64`, against the default chat model group (`--model` picks another). Each worker waits for its answer before sending the next request, which is gentler than real traffic.

## Phase 5: App tracing and a mini eval

A tiny support assistant (`src/llm_bonsai/core/assistant.py`) answers in two steps. First it picks the relevant snippets from 8 built-in FAQ entries by keyword. Then it makes one gateway call using the `support-answer` prompt, stored in **Langfuse prompt management**. That prompt has two versions: `baseline`, and `strict` ("one sentence, only from the context"). The probes create them, and update them when the text in the code changes.

```
$ llm-bonsai probe app
Retrieved  refund-window, refund-time
Prompt     support-answer v1 (label baseline)
Answer     A refund can take 5 to 10 business days to reach the original payment method after it has been approved.

Langfuse trace dfcde0493699dd891ea1b58533e92156
  support-assistant (span) 2565 ms
     retrieval (retriever) 1 ms
     answer (generation; prompt support-answer v1) 2564 ms
        litellm_request (generation; chat-small, 94 tokens, $0.0119) 2517 ms
           raw_gen_ai_request (span) 2517 ms
```

- **The bottom two levels come from the gateway.** The app sends its `answer` span's id in a `traceparent` header (the W3C standard for passing a trace between services), and the gateway joins that trace instead of starting a new one.
- **Cost is counted once.** Tokens and cost sit on the gateway's generation. The app's `answer` links the prompt version but carries no usage.
- **Every answer links to its prompt version,** so latency, cost and scores break down by version.

```
$ llm-bonsai probe eval --prompt strict
 #   keyword   judge   question                                answer
 1   pass          5   How long do I have to ask for a refund? You have 30 days to request a refund.
 2   pass          5   When will my refund arrive?             Your refund will reach the original payment method within 5 to 10 business days…
 5   pass          5   How soon do you answer a chargeback?    We answer chargebacks within 7 days.
 ⋮   (8 of 8 pass the keyword check, all rated 5, with both prompts)
```

- **Each run is a Langfuse experiment** over the `support-faq` dataset. The dataset items have fixed ids, so both prompts run against the same data. Run names carry a timestamp, because runs with the same name would merge.
- **The keyword check** ignores case and matches from the start of a word, so `30 days` doesn't match `130 days`. It's predictable, but it only knows the words it was given.
- **A judge is only as good as its calibration.** Here every answer is right and rated 5, so this run can't tell a working judge from one that always says 5; the probe says so.
  - Tested separately on known pairs, `qwen2.5:1.5b` gave the reference answer 5 and a wrong one 3 in 7 of 8 pairs. It ranks correctly, but its "3 = partly" lets plain wrong answers off lightly.
  - The smaller `qwen2.5:0.5b` couldn't judge at all.
  - Replies the probe can't parse are recorded as `judge-parsed = 0`, never as a rating.
  - That's why a real judge is **checked against human labels** before anyone trusts it.
- **Retrieval is keyword overlap with crude suffix stripping,** so "chargeback" still finds "Chargebacks". Without it, that question found nothing and the model made up an answer. Real systems use embeddings for this.

## Phase 6: Gateway metrics

The gateway's `prometheus` callback, enabled next to `langfuse_otel` in `src/llm_bonsai/infra/litellm/values.yaml`, serves metrics on `/metrics`. After one smoke run it exports ~300 samples across ~75 metric names. They cover requests, failures, tokens, spend and latency, including time to first token, per key, team and model group.

- **Only admin keys can read them.** No key, or a team key, gets a 401.
- **`/metrics` redirects (307) to `/metrics/`**, so `curl` without `-L` prints nothing.
- **Langfuse and Prometheus answer different questions.** Langfuse keeps every request, so you can dig into one. Prometheus keeps counters you can graph and alert on.
- **Every new key or client adds time series** (one per combination of label values). Labels include the hashed key, the client IP and the user agent. At real scale, trim them with `prometheus_exclude_labels`.

`setup prometheus` is optional and needs the gateway running. It adds one Prometheus pod (`src/llm_bonsai/infra/prometheus/prometheus.yaml`) that scrapes every 15 seconds and keeps a day of data in an `emptyDir`, so the data is gone when the pod is replaced. It used ~36 MiB.

- **Prometheus has its own key.** It belongs to a read-only admin user (`proxy_admin_viewer`) and only works on `/metrics`. It's saved as `LITELLM_KEY_PROMETHEUS` and mounted from a Secret. Tested: it scrapes fine, and gets a 403 on chat and on the management API. A viewer key without that route limit could still call models and spend budget.
- **It scrapes each gateway pod separately,** found through the Kubernetes API with a Role that can only read pods in `gateway`. Through the Service, each scrape would land on a different replica and the counters would jump around. With 2 replicas, both showed up as `UP`.
- **Config changes apply without a restart** (`--config.auto-reload`). The ConfigMap is mounted as a directory, because a `subPath` mount never sees updates.
- **Every throwaway probe key leaves its own series** for the whole day of retention: ~620 series after a few probes.
- **Not covered:** Grafana and alerting. At scale that's the Prometheus Operator, with a `ServiceMonitor` and recording rules.

## Phase 7: Making it yours: namespaces and the lab config

Until here, everything ran in one `llm` namespace with the models, teams and URLs written into the code. This phase splits the platform by role and lets one file, [the lab config](configuration.md#the-lab-config), describe what's yours.

| Namespace | Holds | Why on its own |
|---|---|---|
| `gateway` | LiteLLM, and the Postgres and Valkey only it uses | the front door and its state: the part you'd make highly available |
| `models` | Ollama (vLLM later) | model servers scale, and are scheduled, on different terms than the gateway |
| `observability` | Langfuse and its stores, Prometheus | apps and gateways send to it; it can go down without stopping requests |

cert-manager and the ClickHouse operator keep namespaces of their own: they're cluster-wide prerequisites, which `teardown` leaves in place.

`bonsai.toml` declares the domain and ports, the model groups and the teams. Each setup step generates only its share: `setup ollama` turns `[[models]]` into Ollama's pull list, `setup litellm` into the gateway's `model_list`, and `setup teams` into teams, members and keys. Each passes its share to Helm as an overlay on stdin, after the chart's own values file, so the shipped values stay readable.

- **The gateway checks two model lists.** After the default chat group changed, keys had been updated but requests still got `403 … not available for this API key`: LiteLLM also checks the *team's* list. `setup teams` now updates both.
- **A team's limits are shared by all its keys.** At 3 requests a minute, alternating between the team key and a member's key gave ok, ok, ok, then `429 Rate limit exceeded for team` on both.
- **The gateway doesn't check a member's limits against the team's** when it makes the key, so the lab config does: a member asking for more than the team has is refused before anything reaches the gateway.
- **Changing the domain, a port or a model has a cost** of its own: Langfuse logins are bound to the URL it was installed with, and pulling a model takes Ollama offline. [Configuration](configuration.md#the-lab-config) has each one, and which step applies it.

## Phase 8: Reading the platform: status and usage

Two read-only commands answer "is it healthy?" and "who used what?", without opening the web pages.

`llm-bonsai status` uses only `kubectl`, so it works while the gateway or Langfuse is down:

```
$ llm-bonsai status
context llm-bonsai
node llm-bonsai Ready · in use: CPU 0.3 cores, memory 8.9 GiB
The node reports 14 CPUs and 16.6 GiB, the Docker host's: more than the 6 CPUs and 14 GiB `setup cluster` gives minikube, so `kubectl top`'s percentages overstate the room.

 component               ready   restarts             memory   used
 kube-system
   CoreDNS                 1/1          1       39 / 170 MiB    23%
 ⋮
 gateway
   LiteLLM                 1/1          0      0.8 / 2.5 GiB    34%
   Postgres                1/1          0      104 / 512 MiB    20%
   Valkey                  1/1          0       17 / 256 MiB     7%
 models
   Ollama                  1/1          0      1.9 / 2.5 GiB    77%
 observability
   Langfuse web            1/1          0      0.9 / 1.5 GiB    59%
 ⋮
   ClickHouse              1/1          0      1.7 / 2.5 GiB    69%
 ⋮
The platform's pods use 6.9 GiB in all.
✓ the node and every installed component are ready
```

- **Memory against each limit is the number to watch.** The node reports the Docker host's resources, not minikube's (phase 0), so Kubernetes' own percentages overstate the room. A container near its limit is the one that gets OOM-killed, and `status` marks restarts caused by that with `last OOMKilled`.
- **Optional pieces are never failures.** Without Prometheus, its row says "no pods (optional)". A required piece that isn't ready makes the command exit with 1, with Kubernetes' reason.

`llm-bonsai usage` adds up requests, tokens and spend per team and member, end user or model group ([using it](using-the-lab.md#usage)). It reads the gateway's daily activity endpoints with the master key.

- **Days are UTC days, both ends included.** That's how the gateway stores them.
- **`/global/spend/report` is enterprise-only;** the daily activity endpoints aren't.
- **The gateway itemises only the top keys by spend,** so `usage` asks for up to 1000 and puts any remainder under `other keys`. Each team's keys always add up to the team.
- **Deleted teams keep their history but lose their name.** `usage` recovers it from their keys and marks the row `deleted team`.
- **End-user totals miss requests that name no `user`.** On this platform, 180 of 243 requests didn't. The view says how many it left out, rather than presenting a smaller total as the whole.

## Phase 9: Your own eval suites

`probe eval` scores one built-in dataset. An [eval suite](using-the-lab.md#eval-suites) is your own: a file with cases, a prompt and scorers, run as a Langfuse experiment. Iterating is editing the file and running it again. Here, a capitals suite scored by `exact`, `keyword` and the judge, first run with the city alone (4 of 4 on every scorer), then asked for "a full sentence", with one case swapped:

```
$ llm-bonsai eval run capitals
Suite    …/evals/capitals.toml (4 cases)
Key      support-bot, for the target and the judge
Scorers  exact, keyword, judge (judge: chat-small)
warning: the judge is the target's own model group, chat-small, so it grades its own answers; the lab config has no other chat model group to judge with.
Target prompt eval-capitals v2 on chat-small
Langfuse the prompt changed, so it is now version 2
Langfuse 1 case added: turkey
Langfuse 1 case archived: canada
 ⋮  (the table of answers and scores)
• exact: 0 of 4 answers pass.
• keyword: 4 of 4 answers pass.
• judge (chat-small, 1–5): mean 5.0 over 4 answers.
Side by side with the previous run: http://localhost:3000/project/llm-bonsai/experiments/results?baseline=…&c=…
```

- **Scorers disagree, and that's the information.** `exact` went from 4 of 4 to 0: a sentence such as "The capital of Australia is Canberra." fails it, and passes `keyword` and the judge. Which one is right depends on what the prompt promised: a format, or a fact.
- **Dataset item ids are unique across a Langfuse project,** not per dataset. Two suites with a case called `france` would overwrite each other, so item ids carry the suite's name (`eval-capitals.france`).
- **Langfuse lists experiments by latest activity, not by start.** A run that gets a score later moves back to the top, so the previous run is the one that *started* last.
- **A model judging its own answers is the weakest judge.** The run warns when the judge is the target's model group. A real judge is a stronger model, checked against human labels (phase 5).

## Phase 10: Reaching the platform from other machines

With network exposure (then `exposure = "network"` in the lab config; now `[publish]` in the lab host's `host.toml`), the platform runs on one machine, the lab host, and other machines on the network use it and manage it ([setting it up](install.md#a-lab-host-and-a-workstation), [why it works this way](adr/0002-network-exposure.md)). Here the lab host is a Mac at `192.168.1.104`, and its domain is `192-168-1-104.sslip.io`, a public DNS name that resolves to that address, subdomains included.

`setup cluster` publishes two ports through Docker, on every interface. minikube's own ports stay on loopback:

```
$ docker port llm-bonsai
8443/tcp -> 0.0.0.0:16443        the Kubernetes API
8443/tcp -> 127.0.0.1:53917      minikube's own, as before
30443/tcp -> 0.0.0.0:8443        Traefik's HTTPS NodePort
 ⋮
```

`setup all` then ends with `setup ingress`: Traefik, a CA of the platform's own in cert-manager, a certificate for the three hosts, and an Ingress per page:

```
[10/11] ingress ─────────────────────────────────────────────────
traefik with docker.io/traefik:v3.7.20 has been deployed successfully on ingress namespace!
certificate.cert-manager.io/llm-bonsai-ca created
certificate.cert-manager.io/llm-bonsai-tls created
ingress.networking.k8s.io/langfuse created
ingress.networking.k8s.io/gateway created
middleware.traefik.io/prometheus-basic-auth created
ingress.networking.k8s.io/prometheus created
✓ https://langfuse.192-168-1-104.sslip.io:8443
✓ https://gateway.192-168-1-104.sslip.io:8443
✓ https://prometheus.192-168-1-104.sslip.io:8443
Signed by the platform's CA, saved to …/ca.crt: trust it on the machines that open these pages.
```

Through the LAN address, with the platform's CA:

```
$ curl --cacert ca.crt https://langfuse.$D:8443/api/public/health
{"status":"OK","version":"4.83.0"}
$ curl --cacert ca.crt https://gateway.$D:8443/v1/models -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT"
{"data":[{"id":"chat-small",…},{"id":"embed",…}],"object":"list"}
$ curl https://gateway.$D:8443/                     # without the CA
curl: (60) SSL certificate problem: unable to get local issuer certificate
$ curl --cacert ca.crt https://prometheus.$D:8443/-/ready
401 Unauthorized
$ curl --cacert ca.crt -u admin:$PROMETHEUS_PASSWORD https://prometheus.$D:8443/-/ready
Prometheus Server is Ready.
```

The CLI then drives the platform through a lab home with its own kubeconfig (then from `config export`; now `join`, [ADR 0003](adr/0003-lab-host-and-workstation.md)), here from the lab host itself, through its LAN address, with `KUBECONFIG` pointing nowhere so nothing else could answer. Every kubectl call names that `kubeconfig`, and `status` and `probe smoke` pass over the published API port, port-forwards included:

```
$ export LLM_BONSAI_HOME=~/bonsai-remote
$ llm-bonsai -v status
$ kubectl --kubeconfig ~/bonsai-remote/kubeconfig --context llm-bonsai --request-timeout=10s get nodes -o json
 ⋮
 ingress
   Traefik                 1/1          0       27 / 192 MiB    14%
 ⋮
✓ the node and every installed component are ready
$ llm-bonsai probe smoke
PASS  chat completion (1.3s): 'Purple' via chat-small, 41 tokens
 ⋮
all smoke checks passed
```

- **The pages are told apart by host, not path.** Langfuse can't be served under a path prefix without being rebuilt, so each page gets its own name under the domain, and one certificate covers the three.
- **Streams pass through unbuffered.** A streamed answer through the ingress arrived in 111 chunks over 7.6 s, not in one piece at the end. Traefik flushes server-sent events by default; some ingresses buffer them, or cut them with a request timeout.
- **An application behind a TLS-terminating proxy sees plain HTTP.** LiteLLM builds redirects from the request: `/ui` to `/ui/`, and the login to the UI. It sent the browser to `http://gateway…:8443`, a port that only speaks TLS, so the LiteLLM UI loaded nothing in a browser while `curl` without `-L` looked fine. The gateway's server now trusts the `X-Forwarded-Proto` header Traefik sets (`FORWARDED_ALLOW_IPS`), so every URL it builds is `https://`. Langfuse needed nothing more: its login is bound to `NEXTAUTH_URL`, which already names the HTTPS URL.
- **An outer login would break the programs.** The gateway's keys and Langfuse's API keys travel in the `Authorization` header, so basic auth in front of them would take that header. Only Prometheus, which has no login, gets one.
- **The platform's CA may only sign names under the domain.** Clients trust it by hand, and whoever holds a cluster-admin kubeconfig can read its key, so X.509 name constraints keep it from vouching for any other site. cert-manager doesn't re-issue a CA when only its constraints change, and a new CA wouldn't re-sign the pages' certificate either, so after a domain change `setup ingress` issues both again from scratch.
- **The API server's certificate doesn't name the domain, and needn't.** A workstation's kubeconfig (`join`) sets `tls-server-name` to a name minikube already put in it, so changing the domain later needs `join` again, not a new cluster.

## Phase 11: Closing what doesn't need to be open

Phase 10 put the platform on the network. This phase takes away what nobody needs to reach, inside the cluster and at the ingress. The lab host's own firewall, updates and disk are in [Hardening](hardening.md).

**Network policies.** kindnet, minikube's network plugin, enforces NetworkPolicies through its `kube-network-policies` controller. minikube picks it by default for this platform, and `setup cluster` now asks for it by name (`--cni=kindnet`), since another plugin would ignore the policies without a word. In a throwaway namespace, a pod's Valkey answered another pod before a deny-all policy, and not after:

```
before: PONG
after: BLOCKED
```

`setup namespaces` now applies [`network-policies.yaml`](../src/llm_bonsai/infra/network-policies.yaml). Each platform namespace takes connections only from itself, plus the paths the platform uses between namespaces: Traefik to the pages, the gateway to Ollama and to Langfuse's web pod, Prometheus to the gateway, and the ClickHouse operator to its servers. From a pod in `default`:

```
valkey from default: BLOCKED
ollama from default: BLOCKED
gateway from default: BLOCKED
```

`probe smoke` still passes, traces included, and Prometheus's scrape of the gateway stays `up`.

**The LiteLLM UI's own login.** Without `UI_PASSWORD`, the UI's admin password is the master key, which then gets typed into browsers and kept by password managers. `setup secrets` now generates `LITELLM_UI_PASSWORD`, and the gateway reads it with `UI_USERNAME=admin`. Through the ingress:

```
POST /login admin / LITELLM_UI_PASSWORD   303 → /ui?login=success
POST /login admin / LITELLM_MASTER_KEY    401
```

**The gateway's map, hidden.** LiteLLM answers `/routes` (79 kB, every route) and `/openapi.json` (2.2 MB) without a key. Clients don't need either, so with network exposure the ingress answers 404 for both. The Swagger and ReDoc pages (`/`, `/redoc`) still load, but have no schema to show. Traefik has no middleware that refuses everything, so a second Ingress sends those exact paths through an IP allow list that admits no client, and a priority above the page's own `/`. The health checks stay public:

```
/routes                404
/openapi.json          404
/routes/               404   (after the gateway's redirect to /routes)
/%72outes              404
/health/liveliness     200
/v1/models             401   (no key, as before)
```

**Images by digest.** The plain manifests (Postgres, Valkey, Prometheus) and `probe replicas`' curl client name their image by tag and digest, so a tag pushed again can't change what runs. The digests are the multi-arch indexes', the same ones the cluster had already pulled by tag.

- **A policy follows labels, not Services.** A selector on `app.kubernetes.io/name: litellm` alone would also admit the migrations Job. The policies use the same `component=proxy` pair as the rest of the CLI.
- **Port-forwards and the kubelet's probes don't cross a policy.** Both enter the pod from the node, so `ui`, the probes and the health checks work unchanged.
- **Without a priority, Traefik's order is a tie.** It ranks routers by the length of their rule, and ``Path(`/routes`)`` is exactly as long as ``PathPrefix(`/`)``.

## Phase 12: Your own provider's models

Until now every price in the platform was made up. A model group can now send its requests to a provider, with your key, and the budgets, `usage` and Langfuse show what it really charged ([configuring it](configuration.md#a-providers-models-with-your-key), [why](adr/0004-your-own-provider.md)). For example, OpenAI for chat and Mistral for embeddings, for a team with one member:

```toml
[[models]]
name = "chat-cloud"
provider = "openai"
model = "gpt-5-mini"
key = "OPENAI_API_KEY"
kind = "chat"

[[models]]
name = "embed-cloud"
provider = "mistral"
model = "mistral-embed"
key = "MISTRAL_API_KEY"
kind = "embed"

[[teams]]
alias = "research"
models = ["chat-cloud", "embed-cloud"]
max_budget = 5.00
members = [{ name = "alice" }]
```

`credentials set OPENAI_API_KEY` asks for the key without echoing it. `apply` then reruns only the gateway (`litellm`) and the teams. The phase was checked end to end with a real provider's key, through the ingress:

- **A chat request with the member's key** was answered by the provider. The gateway's `x-litellm-response-cost` header matched the provider's list price for the tokens used, from LiteLLM's own table.
- **The same cost turned up in three places:** the team's spend on the gateway, the generation's `totalCost` in Langfuse (tagged with the team and the key), and `usage`.
- **The same key asking for `chat-small` got 403:** a team reaches only its own model groups. `probe smoke` still ran on `chat-small`.
- **A changed key rolled the gateway, and an unchanged one didn't.** `apply` stayed up to date throughout.

What it taught:

- **The defaults never cost money.** They are the first Ollama group of each kind, wherever a provider's group sits in the list, and the lab config is refused without them. The probes, the probe teams and the eval judge use them, so nothing runs up a bill unless someone names the provider's group.
- **The key never leaves the gateway.** The generated model list says `api_key: os.environ/OPENAI_API_KEY`, and `setup litellm` puts the value in a Secret the gateway reads its environment from. A process reads its environment only when it starts, so a checksum of the keys goes on the gateway's pod: Helm rolls the pod when a key changed, and leaves it alone otherwise. `credentials show` won't print a provider's key at all.
- **A reasoning model spends most of its tokens thinking.** In the test, nearly all the output tokens billed for a one-word answer were reasoning that the answer never shows. A `max_tokens` sized for the visible answer can cut such a model off before it says anything.
- **The cheapest requests round to nothing.** `usage` showed `$0` for a request that cost a few thousandths of a cent, so it now prints `<$0.0001`.
