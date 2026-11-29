# Memory budget

Measured on this stack (`kubectl top`; `llm-bonsai status` shows each piece against its limit). Every container has requests and limits. The cluster gets 14 GiB, so even at its peak the lab leaves more than half of it free.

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

Prometheus is the only optional piece today, and `setup all` doesn't install it. The planned optional pieces (vLLM, Argo CD) go first if memory gets tight.

Adding a piece? It needs requests and limits, its measured RAM goes in this table, and its pods go in `COMPONENTS` (`src/llm_bonsai/catalog.py`) so `status` reports them.
