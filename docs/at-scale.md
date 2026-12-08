# The same platform, at scale

llm-bonsai is a complete platform that works at small scale: the real software, cut down to one replica, small models and tight limits. A platform serving many teams and much more traffic keeps the same shape: one gateway in front of every model, traces for every request, evals for every prompt change, model servers of its own. What changes is how many of each piece there are, where its state lives, and who may reach it. This page goes piece by piece, saying what llm-bonsai does, what a bigger platform would do, and which run in llm-bonsai shows why.

| Piece | In llm-bonsai | At scale | Seen in |
|---|---|---|---|
| Gateway | one LiteLLM pod, everything in one process | several replicas behind a load balancer, autoscaled, drained before they stop | `probe chaos`, `probe replicas` |
| Shared state | Valkey without auth, one pod, reached only from its namespace | managed Redis, highly available, with auth and TLS, shared by every replica | `probe replicas` |
| System of record | one Postgres pod, no backups | managed Postgres with backups, behind a connection pooler | — |
| Model serving | Ollama on CPU or one small NVIDIA GPU, two requests at a time | vLLM on GPU node pools, scaled on queue depth | `probe load` |
| Tracing and evals | Langfuse with one ClickHouse and one Keeper | a replicated ClickHouse cluster (or Langfuse Cloud), object storage, evals in CI | `probe eval`, `eval run` |
| Metrics | one Prometheus pod, a day of data in an `emptyDir` | the Prometheus Operator, recording rules, alerts, dashboards | Prometheus → Targets |
| Access | port-forwards on loopback, or with network exposure an ingress with TLS from llm-bonsai's own CA, each page behind its own login | a public certificate, and single sign-on in front of every page | [ADR 0002](adr/0002-network-exposure.md) |
| Credentials | random dev values in one Kubernetes Secret | a secret manager, rotated keys; provider keys only in the gateway | — |
| Delivery | `llm-bonsai apply`, run by hand | GitOps: Argo CD applies everything from git and reverts drift | — |

## The gateway

**One replica means every restart is an outage.** `probe chaos` deletes the only gateway pod and measures about 20 seconds without service, nearly all of it waiting for the replacement to start. At scale:

- run at least two replicas, with a PodDisruptionBudget so voluntary evictions keep one up;
- add the `/health/drain` preStop hook, so a stopping pod finishes its streams before it goes;
- autoscale on requests or tokens per second, not CPU: the gateway mostly waits on model servers;
- split the API from the admin UI and the management API (llm-bonsai's chart runs them in one process, "monolith mode", to fit).

**Replicas need shared counters.** `probe replicas` shows two replicas without Valkey letting 6 requests through a 3-a-minute limit, because each pod counted alone. With Valkey, 3. At scale, that store is a managed, highly available Redis with auth and TLS; llm-bonsai's Valkey has neither, which is acceptable only because nothing outside the cluster can reach it.

**Budgets are checked before a request and charged after it,** so the request that crosses a budget still succeeds (`probe limits`). With real prices, that's a real overrun: cap `max_tokens`, leave headroom, and alert on spend well before the budget refuses requests. llm-bonsai's prices are made up so that budgets can run out at all.

**Postgres holds every key, team and dollar.** Lose it and every key stops working. At scale it runs managed, with backups, and with a connection pooler such as PgBouncer (the LiteLLM chart ships one in-pod) in front, because every gateway replica holds its own connections.

## Model serving

`probe load` shows the core lesson: past Ollama's two parallel slots, throughput stays flat and time to first token climbs, while the CPU looks equally busy at 2 requests and at 8. **Model servers scale on queue depth, not CPU.** At scale:

- **vLLM instead of Ollama.** It batches requests continuously on the GPU, so one replica serves many requests at once, and it exports `num_requests_waiting`, the metric to scale on.
- **GPU node pools.** The NVIDIA GPU Operator installs drivers and the device plugin; pods ask for `nvidia.com/gpu`; taints keep everything else off the expensive nodes.
- **Cold starts take minutes.** A new replica has to pull its image and load the weights onto a GPU before it answers, so keep a warm minimum and scale up early. llm-bonsai keeps its model loaded for 24 hours for the same reason, at a smaller scale.
- **Several backends per model group, and a fallback group.** The gateway load-balances a group's backends and rests one that keeps failing; when they all fail, a fallback group (`probe fallback`) answers instead, possibly a hosted provider, without clients noticing. llm-bonsai's `chat-broken` falls back from one dead host to the default chat group.

## Tracing and evals

Langfuse's traces live in ClickHouse, which llm-bonsai runs as one server and one Keeper, capped at 2.5 GiB. At scale, ClickHouse runs replicated, with three Keepers for a quorum, and real object storage instead of SeaweedFS. Or llm-bonsai skips all that and uses Langfuse Cloud. `langfuse-web` (the UI and the API that receives traces) and `langfuse-worker` (which writes them into ClickHouse) scale apart.

**The team tag is set by the gateway, not the client** (phase 3), which is what makes per-team views trustworthy. That stays true at any size; what changes is retention, sampling of high-volume traffic, and keeping personal data out of prompts that are stored.

**Evals belong in the delivery pipeline.** In llm-bonsai you run `eval run` after editing a prompt. At scale the same suite runs in CI on every prompt or model change, and the change ships only if its scores hold. The judge needs more care than llm-bonsai gives it: `probe eval` shows a 1.5B judge rating everything 5, which can't be told apart from a judge that always says 5. A judge you rely on is a stronger model, checked against human labels before anyone trusts its numbers.

## Metrics

llm-bonsai's Prometheus scrapes each gateway pod and keeps a day of data in a volume that vanishes with the pod. At scale it's the Prometheus Operator (a `ServiceMonitor` per service), long-term storage, recording rules for the expensive queries, alerts on error rate, latency and spend, and Grafana on top.

**Watch cardinality.** The gateway labels its metrics with the hashed key, the client IP and the user agent. llm-bonsai reached ~620 series after a few probes, because every throwaway key adds its own. At real scale, drop labels with `prometheus_exclude_labels`.

## Access and credentials

By default, every page in llm-bonsai is reached through `kubectl port-forward` on loopback, so nothing listens on the network. Network exposure ([ADR 0002](adr/0002-network-exposure.md)) gives it the shape of a shared platform:

- an ingress in front of each service, over TLS;
- basic auth in front of Prometheus, which has no login of its own;
- administration through the Kubernetes API with a client certificate.

Inside the cluster, network policies let each namespace take connections only from itself, plus the few paths between namespaces llm-bonsai uses: the ingress to the pages, the gateway to Ollama and to Langfuse, Prometheus to the gateway. That is what keeps the rest of the cluster away from Valkey, which has no password. Connections out stay open.

At scale, four things change:

- **The certificate** comes from a public CA, or from a company CA every laptop already trusts. llm-bonsai's own CA has to be trusted by hand.
- **Single sign-on** sits in front of every page, backed by the company's identity provider. In llm-bonsai, each page has its own login.
- **Network policies cover connections out too,** so a compromised pod can't reach the internet or the cloud's metadata endpoint, and each team owns the policies for its own namespace. Services authenticate each other with mutual TLS from a service mesh, rather than trusting whoever can connect.
- **People get their own access to the cluster,** through OIDC and RBAC, from the company's identity provider. llm-bonsai issues each workstation a certificate of its own, which is as far as a platform without an identity provider goes.

Widening the port-forwards to `0.0.0.0` would have been one flag, and it would have put unauthenticated admin pages on the network. [ADR 0001](adr/0001-local-first-network-later.md) records why llm-bonsai didn't.

llm-bonsai's passwords are random values in one Kubernetes Secret, written once. At scale they live in a secret manager (External Secrets, Vault, a cloud's own), rotated, with each service given only its own. The gateway is the only holder of real provider keys; teams get virtual keys from it, which is what makes per-team budgets and revocation possible.

## Delivery

`llm-bonsai apply` installs every piece with Helm, and is safe to re-run. At scale, the same charts and values are applied from git: Argo CD (or Flux) syncs the cluster to the repository and reverts hand edits, so what's running is always what was reviewed.
