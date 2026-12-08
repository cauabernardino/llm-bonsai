# AGENTS.md

llm-bonsai is a small but real GenAI platform: a LiteLLM gateway, Ollama, Langfuse and optional Prometheus, all in a local minikube cluster, built and examined by one typed Python CLI, `llm-bonsai`. It is a home setup for exploring. Output states what happened, with real numbers, and claims only what that run showed.

Use the vocabulary in [GLOSSARY.md](GLOSSARY.md) in code, output and docs. In code, `LabConfig` is the lab config (`bonsai.toml`) and `LabLocation` is where the platform is (lab home, kube context). Before a hard-to-reverse change, read [docs/adr/](docs/adr/): the choice may already be deliberate.

## Commands

`make check` is the gate: ruff (lint and format), mypy and pyright (both strict), and pytest. It needs no cluster, and a change is done when it passes. CI also runs it with `UV_LOCKED=1`, so run `uv lock` after changing dependencies. `uv run ruff format` fixes formatting. Markdown is excluded from ruff, so wrap prose by hand.

`make infra` renders every chart with its values and the CLI's overlays, plus the plain manifests, and validates them with kubeconform against the pinned Kubernetes version. It needs helm, kubeconform and the network; CI runs it on every change. Run it after touching `src/llm_bonsai/infra/`, a chart pin or an overlay function. Renovate bumps versions in the code, the values files' first lines and `docs/pinned-versions.md` together, by their text: `tests/test_docs.py` keeps those in the form its patterns match.

## Rules behind the layout

[CONTRIBUTING.md](CONTRIBUTING.md) has the ground rules, where versions are pinned, and the recipe for adding a probe. Its [repository layout](CONTRIBUTING.md#repository-layout) maps the modules.

- **Keep the CLI a layer.** `core/` holds the domains and never imports `commands/` or Typer; a command parses options, asks for confirmation, calls `core` and renders what it returns.
- **Get clients from the `Lab`**: `lab_of(ctx)` in a command (`commands/context.py`), then `lab.kube`, `lab.gateway`, `lab.langfuse`, `lab.tunnels`; `installer_of(ctx)` for the steps `apply` runs. Closing the `Lab` when the command ends is what stops its port-forwards, even on Ctrl-C or SIGTERM.
- **Run kubectl and helm through `Kube`.** It pins every call to the platform's kube context, and to the lab home's `kubeconfig` when there is one (a platform on another machine), so the CLI never touches another cluster.
- **Commands that drive minikube or Docker run on the lab host.** From a workstation they run there over SSH: a `host` command calls `over_ssh(lab, [...])` (`commands/host.py`) and returns when it ran, and otherwise `location.require_lab_host(...)`. The lab host runs the same llm-bonsai version ([ADR 0005](docs/adr/0005-the-lab-host-over-ssh.md)); SSH is the user's `ssh` binary, never a Python library.
- **Say where the platform is when an action deletes, writes credentials, measures or reports state.** Use `kube.remote_host()` (None on the lab host) or `on_lab_host(lab)` in a prompt, and don't add a banner to every command. `Kube` turns "can't reach the API" into one lab-host error, so callers don't need to.
- **Read credentials through `lab.credentials` (`Credentials`), never `os.environ`.** They live in the cluster, in one Secret every machine shares; a key exported for another Langfuse must not reach the platform.
- **Pass secrets on stdin** (`kube.apply_objects`, `kubectl apply -f -`): `shell.run` prints the full argv when a command fails.
- **Raise `LabError` (`errors.py`) for expected failures,** with a message that names the fix. Let management-API `httpx.HTTPStatusError`s propagate. `cli.main` prints both, and `cli.describe` leaves out the query string, which could hold a key. Anything else is a bug: `cli.bug` prints the traceback, then points at `debug bundle` and the issues.
- **Build every URL a person sees with `lab.access.url(page)`** (`config/access.py`), never from a literal `localhost`. It takes the domain and ports the lab host publishes on (`lab.host_facts`, from the ConfigMap `host up` writes), so it reads the cluster, or the lab config's local ports. With network exposure it is `https://<page>.<domain>:<https port>`. Probes' own tunnels (`tunnels.url`) are internal and stay on loopback, on either exposure.
- **Each fact has one owner** ([ADR 0003](docs/adr/0003-lab-host-and-workstation.md)). The lab host's machine (cluster size, published domain and ports) is `host.toml` (`lab.host_config`), read only on the lab host. Workstations read what it ran from the cluster (`lab.host_facts`). The platform is `bonsai.toml`.
- **The lab config is shared through the cluster.** A command that applies it calls `confirm_lab_config(lab)` first and `apply.share(...)` after it succeeds, so other workstations see it and a stale copy can't quietly undo it.
- **Every step `apply` runs records what it applied** (`core/install/applied.py`), and `core/apply.py` lists it in `STEPS`, in run order, with its inputs in `wanted`: that's how `apply` knows to run it. Inputs are what the step installs (its part of the lab config, chart versions, manifest hashes, credentials by checksum, never their values), so a new llm-bonsai, a missing generated credential or a changed provider key counts too. A new step needs all three, and its installer method in `steps` (`commands/apply.py`). Each record also stamps the CLI's version, kept out of the inputs; anything else that installs over the platform calls `applied.refuse_if_newer_applied` first, as `apply` and `probe replicas` do, so an older CLI never downgrades it.
- **Pass values generated from the lab config to helm as an overlay on stdin** (`kube.helm_upgrade(chart, overlay=…)`), after the chart's values file, so the shipped values stay readable.
- **Validate data from outside with pydantic, at the boundary.** API JSON becomes an `ApiRecord` (`models/`, one module per context; `Model.model_validate(json)`), and `bonsai.toml` becomes strict `lab_config` models. Types a probe builds from numbers it already holds stay plain dataclasses.
- **Take model groups from the lab config** (`lab.config.default_chat`, `.default_embed`, `.models`), never a literal `"chat-small"`: a user's `bonsai.toml` can replace them all. A group is Ollama's (`ollama` set) or a provider's (`provider`, `model`, `key`); the defaults are always Ollama's, and nothing may pick a provider's group unless the user named it, since it spends real money. Fixed names (namespaces, Services, components, probe teams, `chat-broken`) come from `catalog.py`; credential names from `catalog.key_var`. The teams the teams step and `chat --as` work with are `core.teams.planned(config)`: the probe teams, then the lab config's. Namespaces are also spelled out in `src/llm_bonsai/infra/`, so a renamed one changes both.
- **Probes follow `report.py`.** It never parses rich markup, because model answers are full of brackets. The decisions behind a probe's summary live in pure functions (`takeaways`, or `assess` in chaos) tested in `tests/test_takeaways.py`, including the branch where the platform misbehaves. `probe smoke` is the pass/fail exception.
- **Warnings and waiting notes go to stderr** (`report.warning`, `report.progress`), like errors, so output meant for a pipe (`--format json`) stays clean.
- **Gateway clients have `max_retries=0` on purpose.** The probes show what the gateway really does, so keep retries out of gateway calls.
- **Probes that use up a budget or a rate limit run on `gateway.temporary_key(...)`**, so the long-lived team keys survive re-runs.
- **Tests use fakes**: `httpx.MockTransport` for the gateway (`tests/test_gateway.py`) and recorded argv for `Kube` (`tests/test_kube.py`). Anything that needs a cluster is checked by running it.

## Verifying against a live platform

When a cluster is up (`kubectl --context "${LLM_BONSAI_CONTEXT:-llm-bonsai}" get nodes`), run what your change touches. Each probe opens its own port-forwards.

| You changed | Run |
|---|---|
| anything on the request path | `uv run llm-bonsai probe smoke` (~20 s): chat, streaming, embeddings, model access, both traces |
| a values file or manifest under `src/llm_bonsai/infra/` | `make infra`, then `apply` (its hash changed, so it reruns that step), then `status` and `probe smoke`; a new or relabelled workload also needs its entry in `catalog.COMPONENTS` |
| a probe | that probe, end to end, and read its summary against its own numbers |
| `host add` or the `host` commands over SSH | `host add` against the prepared lab host twice (the second changes nothing), then `host check` and `host up` from the workstation; after a version bump, `host upgrade` |
| `[ports]`, `host.toml`, the ingress, `join` or `workstations` | with `[publish]` in the lab host's `host.toml` (a new cluster: `host down`, `host up`, `apply`): `curl --cacert ca.crt` each page through the domain, and `status` and `probe smoke` from a workstation that ran `join` |
| a probe that redeploys (`install_litellm` with `--set` values) | that probe, then check the platform is back to one replica: its overrides last until the next `apply` |
| eval suites or scorers | `eval init` a suite, `eval run` it twice with an edit in between (the second links a comparison), then `probe eval` |
| teams or keys | `apply --only teams --force` twice (the second run must change nothing), then `probe smoke`; for `apply --prune`, a team and a member in `bonsai.toml`, removed again |
| `apply`, or what a step records | `apply --dry-run` after one edit to `bonsai.toml` (only that edit's steps), `apply`, then `apply` again: it must say the platform is up to date |

The platform's credentials are its identity: their passwords are baked into the platform's databases. They live in the cluster (`kube-system/llm-bonsai-credentials`); the lab home, `~/.config/llm-bonsai` unless `LLM_BONSAI_HOME` says otherwise (a checkout is not a lab home by itself), holds the configs and the kubeconfig. Ask the user before:
- changing or deleting the credentials Secret, or `credentials import`;
- `credentials generate --force`;
- `teardown`, `host up`, `host down` or any `--yes`;
- deleting volumes or Secrets;
- installing system tools;
- touching a kube context other than the platform's.

## Gotchas the code can't tell you

- **Chart value keys drift between versions.** Read them from the pinned chart (`helm show values <chart> --version <pinned>`) or its templates. A guessed key is silently ignored.
- **A connection between namespaces needs a NetworkPolicy.** kindnet enforces them (`host up` asks minikube for it with `--cni=kindnet`; a plugin that doesn't would silently ignore them), and `infra/network-policies.yaml` lets each platform namespace take connections only from itself plus the paths it lists. A new caller of the gateway, Ollama or Langfuse from another namespace times out until it's listed there. Port-forwards and the kubelet's probes aren't affected.
- **The plain manifests pin images by digest** (`image:tag@sha256:…`, the multi-arch index's). Bump both together: `docker buildx imagetools inspect image:tag`.
- **After redeploying the gateway,** call `gateway.after_redeploy()` before the next request. A port-forward pins one pod and can land on a Terminating one that never answers.
- **Select gateway pods with `GATEWAY_POD_LABELS`.** It adds `component=proxy`; `app.kubernetes.io/name=litellm` alone also matches the migrations Job.
- **Langfuse v4 reads are eventually consistent and narrow.** Poll with `langfuse.wait_for_generations` or `wait_for_trace`. `/api/public/traces` is disabled, and the observations `tags` filter is silently ignored, which is why each run tags its requests with a unique user id (`langfuse.run_id`).
- **Docker publishes a cluster's ports, and passes it the GPU, only when minikube creates it.** Network exposure or `gpus = "nvidia"` on an existing platform means a new cluster; the ingress step checks with `docker port` and refuses otherwise, and `host up` reads the GPU from the container's device requests. minikube passes GPUs only on Docker's container runtime, so a GPU cluster runs on it and the others keep minikube's default (containerd).
- **Before changing gateway, limit or Langfuse behaviour,** read the lessons in [docs/how-its-built.md](docs/how-its-built.md) and [docs/troubleshooting.md](docs/troubleshooting.md). They record measured LiteLLM and Langfuse v4 behaviour: 422 for budgets vs 429 for rate limits, batched spend writes, `langfuse_otel` rather than the classic callback, and logins bound to `NEXTAUTH_URL`.

## Keeping the docs true

Docs change in the same PR as the behaviour they describe; CONTRIBUTING says which tables. New terms go in GLOSSARY.md, and hard-to-reverse trade-offs get an ADR. This file changes when one of its rules or gotchas does. `tests/test_docs.py` checks links and anchors.
