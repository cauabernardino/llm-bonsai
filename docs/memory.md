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

Prometheus is optional: `apply` installs it only with `[prometheus] enabled = true` in the lab config. Traefik runs only with network exposure; at about 30 MiB it doesn't move the totals.

**On native Linux a 16 GB machine is enough,** run without a desktop. The cluster's 14 GiB is a cap, not a reservation. On a 16 GB notebook with Debian 13 (15.4 GiB visible), the whole platform ran with Prometheus:

- **Right after the first `apply`, with Ollama's model not yet loaded:** `status` put the platform's pods at 2.9 GiB (their working set, as `kubectl top` measures it), and `free` showed 8.9 GiB available. `free` also counts the node's own processes and caches.
- **Later, after probes:** 5.6 GiB.

Those readings are lower than the table, which was measured on the Mac at its idle and peak points.

`host check` follows minikube's rules there: it refuses a cluster bigger than the machine (below 14 GiB, preflight fails), and warns when it leaves under 1 GiB for the system (below 15 GiB, preflight warns). Docker Desktop is held to 16.5 GiB: below that, its VM can run out of memory under the platform ([troubleshooting](troubleshooting.md)).

Adding a piece? It needs requests and limits, its measured RAM goes in this table, and its pods go in `COMPONENTS` (`src/llm_bonsai/catalog.py`) so `status` reports them.

## Ollama's memory

Ollama's limit is `[ollama] memory_limit` (2560Mi by default). What a loaded model takes is its weights plus a KV cache, the memory of each request's context: `llm-bonsai models ps` shows both together, and `status` lists them under the table. With the defaults, `qwen2.5:1.5b` is 940 MiB on disk and took 1.3 GiB loaded, and `nomic-embed-text` 371 MiB.

Three more `[ollama]` settings decide what that costs. Unset, each is Ollama's own default.

| Setting | Ollama's default | What it changes |
|---|---|---|
| `max_loaded_models` | 3 | How many models stay in memory at once. A request for another one unloads an idle one first, which makes it wait. Set it to the number of model groups you use together, and size `memory_limit` for all of them. |
| `context_length` | 4096 tokens, on a CPU or a GPU under 24 GiB | The context a request gets unless it asks for another. The KV cache grows with it, and Ollama keeps one per parallel request of a chat model (two here, `OLLAMA_NUM_PARALLEL`; an embedding model gets one). Set, it also stops Ollama from shrinking the context by itself when memory runs short. |
| `kv_cache_type` | `f16` | `q8_0` stores the KV cache in about 53% of the memory of `f16`, and `q4_0` in about 28%, with a little less accuracy. They need flash attention, which the platform turns on with them. |

For `qwen2.5:1.5b` (28 layers, 2 KV heads of 128 dimensions), the KV cache works out to 28 KiB per token in `f16`. The default 4096 tokens times two parallel requests come to 224 MiB, and `q8_0` to about 119 MiB. These are computed, not measured: `models ps` after an `apply` shows what a setting really changed.

With the GPU (`gpus = "nvidia"`), Ollama puts as many of a model's layers in the GPU's memory as fit, and runs the rest on the CPU; `models ps` shows the share on the GPU. It doesn't make Ollama need less RAM: on a 2 GiB MX330, with 64% of `qwen2.5:1.5b` on the GPU (20 of its 29 layers, with the platform's two parallel requests), Ollama's pod still used 1,654 MiB, 758 MiB of it shared memory, about what the model takes on a CPU. So size `memory_limit` as without the GPU. An embedding model loaded beside the chat model got only a quarter of its layers on that GPU, which made it slower than on the CPU.

`apply` loads the default chat model right after Ollama restarts, so the first request doesn't wait for it; Ollama then keeps it loaded for 24 hours.
