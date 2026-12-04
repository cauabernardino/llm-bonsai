# Memory budget

Measured on this stack (`kubectl top`; `llm-bonsai status` shows each piece against its limit). Every container has requests and limits. The cluster gets 14 GiB, so at its peak the platform still leaves about 4.5 GiB free.

| Piece | Idle | Peak |
|---|---|---|
| LiteLLM (one pod) | ~0.9 GiB | ~1.8 GiB (at startup) |
| Ollama with `qwen2.5:1.5b` loaded | ~1.8 GiB | ~1.9 GiB (serving 2 requests) |
| Postgres + Valkey | ~100 MiB | ~100 MiB |
| Langfuse stack | ~3.5 GiB, ClickHouse ~1.5–1.9 GiB of it | ClickHouse up to its 2.5 GiB limit |
| Kubernetes system pods | ~1.2 GiB | ~1.2 GiB |
| cert-manager + ClickHouse operator | ~0.2 GiB | ~0.2 GiB |
| Prometheus (optional) | ~40 MiB | ~40 MiB |
| Traefik (network exposure only) | ~30 MiB | ~30 MiB |
| **Total** | **~7.8 GiB** | **~9.5 GiB** |

**ClickHouse's figure is mostly not data.** Langfuse's traces take under a MiB in this platform; ClickHouse fills its tables with its own metrics instead. Its container is charged ~0.9 GiB for the server itself, ~0.4 GiB of page cache for its files, and kernel memory that `memory.stat` doesn't itemise. It has never been OOM-killed; the 2.5 GiB limit leaves room for that kernel share.

Prometheus is optional: `apply` installs it only with `[prometheus] enabled = true` in the lab config. Traefik runs only with network exposure; at about 30 MiB it doesn't move the totals. The planned optional pieces (vLLM, Argo CD) go first if memory gets tight.

**On native Linux a 16 GB machine is enough,** run without a desktop. The cluster's 14 GiB is a cap, not a reservation. On a 16 GB notebook with Debian 13 (15.4 GiB visible), the whole platform ran with Prometheus:

- **Right after the first `apply`, with Ollama's model not yet loaded:** `status` put the platform's pods at 2.9 GiB (their working set, as `kubectl top` measures it), and `free` showed 8.9 GiB available. `free` also counts the node's own processes and caches.
- **Later, after probes:** 5.6 GiB.

Those readings are lower than the table, which was measured on the Mac at its idle and peak points.

`host check` follows minikube's rules there: it refuses a cluster bigger than the machine (below 14 GiB, preflight fails), and warns when it leaves under 1 GiB for the system (below 15 GiB, preflight warns). Docker Desktop is held to 16.5 GiB: below that, its VM can run out of memory under the platform ([troubleshooting](troubleshooting.md)).

Adding a piece? It needs requests and limits, its measured RAM goes in this table, and its pods go in `COMPONENTS` (`src/llm_bonsai/catalog.py`) so `status` reports them.
