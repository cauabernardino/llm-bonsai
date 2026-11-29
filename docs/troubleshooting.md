# Troubleshooting

Find the symptom, check the cause, apply the fix. `llm-bonsai setup preflight` catches most host problems before they show up here.

| Symptom | Cause | Fix |
|---|---|---|
| LiteLLM exits immediately with **code 132**, no logs | `Illegal instruction`: older Docker Desktop VMs on Apple Silicon advertise SVE2, which the chip lacks. Check with `docker run --rm python:3.13-slim python -c "import ctypes; print(bool(ctypes.CDLL(None).getauxval(26) & 2))"` (`True` = affected). | Update Docker Desktop, then `llm-bonsai teardown --cluster`, `setup cluster` and `setup all`. |
| The whole cluster stops; `docker inspect llm-bonsai` shows `OOMKilled=true` | The Docker VM barely exceeds minikube's limit, so the VM itself runs out. | Give Docker Desktop ≥ 17 GB. That restarts its VM and stops minikube, so then run `minikube start -p llm-bonsai`. |
| LiteLLM `OOMKilled` / `CrashLoopBackOff` (`status` shows `last OOMKilled` next to the restarts until the next restart) | It needs ~1.8 GiB to start, though it settles at ~1.2 GiB. | Keep its limit ≥ 2.5 GiB. |
| After `teardown` + `setup all`, ClickHouse crash-loops with `Coordination error: Not authenticated` | Old data came back: minikube's provisioner only deletes volumes it created since its last restart, and a same-name claim reuses the old directory. | `teardown` now removes leftover volumes; run it again, then `setup all`. |
| `langfuse-web` crash-loops right after install: `lookup langfuse-clickhouse-headless ... no such host` | ClickHouse isn't up yet. | Wait 1–2 min; else `kubectl get clickhousecluster,keepercluster -n observability`. |
| Langfuse chart: `ClickHouse operator CRDs not found` | The operator and cert-manager must come first. | `setup cert-manager`, `setup clickhouse-operator`, then `setup langfuse`. |
| No traces in Langfuse | Wrong callback, host or keys. | `callbacks` must include `langfuse_otel`; check `LANGFUSE_OTEL_HOST` and that the `litellm-langfuse` Secret matches `.env`. |
| `GET /api/public/traces`: "not available ... v4 events_only mode" | Expected in Langfuse v4. | Use `/api/public/v2/observations`. |
| `helm upgrade`: `another operation ... is in progress` | An interrupted `helm` run left the release pending. | If it was the first install: `helm uninstall litellm -n gateway`, then `setup litellm`. |
| `helm upgrade`: `conflict with "kubectl-set"` | Helm 4 uses server-side apply, and a field was edited by hand. | Undo the edit, or run the upgrade once with `--force-conflicts`. |
| Embeddings: 400 `encoding_format ... not supported by ollama` | The OpenAI SDK's default base64 encoding. | Keep `drop_params: true`, or send `encoding_format="float"`. |
| `could not port-forward svc/...` | The cluster is down, or the lab isn't installed. | `minikube start -p llm-bonsai`, or `llm-bonsai setup all`. |
| `no kube context 'llm-bonsai'` | The lab's cluster doesn't exist yet, or it was created by an earlier version in the `minikube` profile. | `llm-bonsai setup cluster`, or `export LLM_BONSAI_CONTEXT=minikube`. |
| `teardown`: `namespace … wasn't created by llm-bonsai` | `gateway`, `models` or `observability` exists without the lab's label: someone else's, or created by an earlier version. | If it's the lab's, `llm-bonsai setup namespaces` labels it; otherwise leave it alone. |
| `setup secrets`: `… lacks N generated values, but the cluster already has …` | `.env` is new or incomplete (a different lab home, or the file was lost) while the lab's database passwords are still in the cluster. | Set `LLM_BONSAI_HOME` to the directory with the original `.env`. If it's gone, `llm-bonsai teardown` (which wipes the data) and then `setup all`. |
| A probe says `the gateway didn't answer` | The gateway pod is restarting or still starting. | `llm-bonsai status`, then the gateway's logs (`kubectl -n gateway logs deploy/litellm`). |
| 2 gateway replicas left running after killing `probe replicas` | It restores on errors and a single Ctrl-C, not when killed outright. | `llm-bonsai setup litellm`. |
| `setup ollama`: `deployment "ollama" exceeded its progress deadline` | The new pod pulls every model before it turns Ready, and a big download outlasts Kubernetes' 10 minutes. Rarely, a pull stalls with all its bytes on disk: `ollama list` doesn't show the model, and the `…-partial` file under the volume's `models/blobs/` stops changing. | Run `setup ollama` again; the download resumes. For a stalled one, delete its `sha256-…-partial*` files (`minikube ssh -p llm-bonsai`, under `/tmp/hostpath-provisioner/models/ollama/models/blobs/`), then `kubectl -n models delete pod -l app.kubernetes.io/name=ollama`. |
| `400`: `Invalid model name passed in model=…` | `[[models]]` changed, but the gateway still has the old list. | `llm-bonsai setup litellm`. |
| `403`: `… not available for this API key` or `team not allowed to access model` after changing `[[models]]` | The probe teams' keys and teams still allow the old default model groups. | `llm-bonsai setup teams`. |
| Ollama `OOMKilled` after changing `[[models]]` | The models plus a KV cache per parallel request don't fit in `[ollama] memory_limit`. | Raise it in the lab config, then `setup ollama`. |
| `connection refused` on `localhost:3000`, `:4000` or `:9090` (the default ports; `llm-bonsai config show` has yours) | Only `llm-bonsai ui` forwards those ports. | Run `llm-bonsai ui`. |
| `llm-bonsai ui`: `port ... already in use` | Usually a leftover `kubectl port-forward`, or a dev server on the same port. | `pkill -f 'port-forward svc/'`, free the port (`lsof -i :3000`), or move the page with `[access.ports]` in the [lab config](configuration.md#the-lab-config). |
| Langfuse login fails, or `ui` warns `Langfuse was installed for …` | The domain or Langfuse's port changed in the lab config; Langfuse only accepts logins on the URL it was installed with. | `llm-bonsai setup langfuse`. |
| `curl … /metrics` prints nothing | The 307 redirect to `/metrics/`. | Add `-L`, or use `/metrics/`. |
| 401 with `Received='sk-****…', expected to start with 'sk-'` | The key was read from `.env` with its quotes (e.g. via `cut`). | Source the file instead: `set -a; . <lab home>/.env; set +a`. |
| `probe app` / `probe eval`: `NotFoundError` from Langfuse | Langfuse was reset while a run started. | Re-run; the probes recreate the prompt and dataset. |
| `kubectl top` shows tiny or stale numbers, or `status` shows `?` for a new pod's memory | metrics-server lags up to a minute. | Wait and retry. |
| `kubectl top node` says the node is barely used | With the docker driver the node reports the Docker host's CPUs and memory, not the 6 CPUs and 14 GiB `setup cluster` gives minikube. | Read the lab's own use from `llm-bonsai status`. |
| Odd `kubectl` errors | The client is more than one minor version from the server (`llm-bonsai setup preflight` flags a kubectl that's too old). | Install a current `kubectl` (`brew install kubernetes-cli` on macOS), and check `which kubectl`. |
