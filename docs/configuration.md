# Configuration

Everything works without configuration. This page covers where the platform keeps its files, what each setting in its two config files does, and how it stays out of your other clusters. [Installing](install.md) walks through setting the platform up, on one machine or on a lab host driven from a workstation. Eval suites live in the lab home too, and have [their own page](using-the-lab.md#eval-suites).

## Lab home

The CLI ships its Helm values and manifests inside the package, so an installed `llm-bonsai` needs no checkout. Your own files live outside it, in the **lab home**:

- `bonsai.toml`: your [lab config](#the-lab-config), if you write one;
- `host.toml`: the lab host's [host config](#the-host-config), if you write one;
- `evals/`: your [eval suites](using-the-lab.md#eval-suites), one `.toml` file each, once `eval init` writes the first;
- with [network exposure](install.md#a-lab-host-and-a-workstation), `ca.crt`, the platform's CA, and on a workstation a `kubeconfig` that reaches the lab host.

The lab home is **`~/.config/llm-bonsai/`** (or `$XDG_CONFIG_HOME/llm-bonsai/`), unless `$LLM_BONSAI_HOME` points elsewhere. That's the same whether the CLI is installed or run from a checkout with `uv run`. When developing, point `LLM_BONSAI_HOME` at the checkout or a folder of your own ([dev loop](../CONTRIBUTING.md#dev-loop)).

## Credentials

The platform's passwords and keys aren't in the lab home: they live in the cluster, in the Secret `kube-system/llm-bonsai-credentials` ([ADR 0003](adr/0003-lab-host-and-workstation.md)). Every machine that drives the platform reads and writes the same ones over the Kubernetes API.

```bash
llm-bonsai credentials show                       # every credential's name
llm-bonsai credentials show LITELLM_MASTER_KEY    # one value, alone on its line, for $(…); never a provider's key
llm-bonsai credentials set OPENAI_API_KEY         # a provider's key, asked for without echoing it
llm-bonsai credentials backup ~/lab.env           # all of them, to a new file only you can read
llm-bonsai credentials import ~/lab.env           # back into the cluster: adds, never replaces
```

- **`setup secrets` generates them once,** as random dev values, and keeps them on re-runs. `setup teams` adds a key per team and member, `setup ingress` Prometheus's password, and `setup prometheus` its scrape key.
- **`teardown` keeps them; `teardown --cluster` deletes them.** A rebuilt platform gets the same passwords and keys. Before deleting the cluster, `credentials backup` keeps a copy; `credentials import` restores it into a new cluster, before `setup all`.
- **Their values are baked into the platform's databases.** `setup secrets` refuses to generate new ones while the databases' Secrets exist, and `import` refuses to replace a value (`setup secrets --force` overrides). The LiteLLM UI's password, `LITELLM_UI_PASSWORD`, is the exception: nothing stores it, so a platform made before it existed gets one from its next `setup secrets`.
- **They're stored as a Kubernetes Secret,** base64, without encryption at rest in the cluster's etcd. On a lab host, [encrypt its disk](hardening.md#encrypt-the-disk); anyone with the kubeconfig can read them, like everything else in the platform.

## The lab config

Write a commented starter with every default, then edit it:

```bash
llm-bonsai config init    # writes bonsai.toml in the lab home; never overwrites one
llm-bonsai config show    # each setting, whether the file sets it, which step applies it, and what isn't applied yet
llm-bonsai apply          # reruns only the steps whose part of the file changed; --dry-run says which
```

The file starts with `version = 1`, its schema version. Then come its tables, each optional.

**Applying a change.** Each setup step that follows the lab config (`ollama`, `langfuse`, `litellm`, `ingress`, `teams`) records what it applied in the cluster, in the ConfigMap `kube-system/llm-bonsai-applied`, whichever machine ran it. `apply` compares that with the file, and with the domain the lab host publishes, and reruns only the steps that differ, in `setup all`'s order. A new memory limit reruns `ollama`; new model groups rerun `ollama` and `litellm`, and `teams` too when the default chat group changes, since the probe teams follow it; a new domain on the lab host reruns `langfuse` and `ingress`.

- **A platform set up before this** has no record yet: its first `apply` runs all five steps once.
- **`setup litellm --set …`** overrides the lab config, so it drops the gateway's record: the next `apply` puts the gateway back.
- **A new llm-bonsai counts too.** Each Helm step records its chart's version and its values file, so after an upgrade `apply` reruns the steps whose charts or values moved.
- **Teams beyond the file keep `teams` pending.** `apply` doesn't delete teams; while the gateway has one the file no longer declares, `teams` stays not applied, and `setup teams --prune` removes it.
- **`teardown` drops the whole record.** `apply` sets up nothing: `setup all` installs a platform, and repairs one.

**One lab config for every workstation.** Each machine edits its own `bonsai.toml`, but the cluster keeps the one last applied, comments and all, with who applied it and when (the ConfigMap `kube-system/llm-bonsai-lab-config`). `apply` and the `setup` steps that follow the lab config share the file they applied.

- **`config show` says whether this file is the shared one.** Comments and layout don't count, only what the file sets.
- **`llm-bonsai config pull`** takes the shared one into this lab home, keeping the old file as `bonsai.toml.before-pull`. `join` does it for a new workstation that has no `bonsai.toml` yet.
- **Applying a different one asks first.** When another machine applied the shared one and this machine's file differs, `apply` and those `setup` steps ask before going on, so a stale copy doesn't undo what another workstation set up. `--yes` on `apply` or the `setup` step skips the question, for scripts.
- **Eval suites aren't shared.** Copy `evals/` between workstations yourself.

### Ports

```toml
[ports]                     # the local ports `llm-bonsai ui` serves each page on, at localhost
langfuse = 3000
gateway = 4000
prometheus = 9090
```

- **They apply with local exposure only.** When the lab host publishes the platform ([`[publish]`](#publish)), its ingress serves every page over HTTPS instead, and `ui` lists where.
- **Langfuse only accepts logins on the URL it was installed with.** After changing its port, run `llm-bonsai setup langfuse`. `ui` warns until you do.

### Models

The gateway's model groups, served by the platform's Ollama or, with your own key, by a provider. Declaring `[[models]]` replaces the defaults as a whole:

```toml
[[models]]
name = "chat-small"               # what clients ask the gateway for
ollama = "qwen2.5:1.5b"           # any tag from https://ollama.com/library
kind = "chat"                     # or "embed"
price = { input = 0.0001, output = 0.0002 }   # optional, made-up $ per token

[[models]]
name = "embed"
ollama = "nomic-embed-text"
kind = "embed"

[ollama]
memory_limit = "2560Mi"           # room for the loaded models plus a KV cache per parallel request
```

- **The first chat group and the first embed group that Ollama serves are the defaults.** The probes, `chat` and the eval judge use them, and so do the probe teams' keys, so the list needs at least one of each.
- **`chat-broken` is always there.** The probes add it: it points at a host that doesn't exist and falls back to the default chat group. It's not a name you can use.
- **Prices are made up on purpose.** Local models cost nothing, and without a price per token no budget could ever run out. `probe limits` needs one on the default chat group, and sizes its budget from it.
- **A bigger model needs more memory.** Raise `memory_limit` with it, and keep the cluster's 14 GiB in mind ([memory budget](memory.md)).
- **After a change,** run `setup ollama` (pulls new models), `setup litellm` (the gateway's list), then `setup teams` (the probe teams' keys follow the defaults). A model you remove stays on Ollama's disk until `teardown`; `config show` lists those.
- **Pulling takes Ollama offline.** The chart replaces the pod and pulls every model before the new one turns Ready, so no model group answers until the download finishes. `setup ollama` gives up after Kubernetes' 10-minute progress deadline; a big model on a slow link may need a second run, which picks up where the download stopped.

#### A provider's models, with your key

A model group can also send its requests to a provider (OpenAI, Anthropic, Gemini, Mistral, or any other [LiteLLM supports](https://docs.litellm.ai/docs/providers) with a single API key), over the internet, at its real prices:

```toml
[[models]]
name = "chat-cloud"
provider = "openai"               # LiteLLM's name for the provider
model = "gpt-5-mini"              # the provider's name for the model
key = "OPENAI_API_KEY"            # the credential holding its key: a name ending in _API_KEY
kind = "chat"

[[models]]
name = "embed-cloud"
provider = "mistral"
model = "mistral-embed"
key = "MISTRAL_API_KEY"
kind = "embed"
```

```bash
llm-bonsai credentials set OPENAI_API_KEY    # asks for it without echoing; never as an argument
llm-bonsai credentials set MISTRAL_API_KEY
llm-bonsai apply                          # the gateway's model list and keys, then the teams
```

- **It costs real money.** No default ever uses it: the probes, the probe teams and the eval judge stay on Ollama. It's used only where you name it: a team's `models`, a suite's `target.model`, `chat --model`, `probe load --model`. `chat --as` picks it only for a key that may use nothing else.
- **Give every team that may use it a `max_budget`,** in real dollars. `setup teams` warns about a team without one. The gateway refuses a team's requests once its spend passes the budget.
- **LiteLLM prices it,** from its own list of every provider's prices, so a provider's group takes no `price`. `usage`, the gateway's spend and Langfuse's costs all show what the provider charges.
- **The key stays in the gateway.** `setup litellm` copies the keys the model groups name from the platform's [credentials](#credentials) into the gateway's environment, and a checksum of them on its pod restarts it when one changed. `apply` follows the lab config, not the keys: after `credentials set`, run `setup litellm`. The model list in its config names only the variable. Clients only ever hold the gateway's keys.
- **A missing key stops `setup litellm`,** naming the `credentials set` that fixes it.
- **A provider's key is write-only.** `credentials show` lists its name but never prints it; `credentials set` replaces it, and `credentials backup` keeps a copy with the rest.

### Teams

Teams of your own, next to the probe teams (`payments-ai` and `support-bot`), which always exist and can't be configured. `config init` starts you with one: `lab`, on `chat-small`, with you as its member, named after your login (`chat --as lab/<you>`). Add each model group you declare to its `models`. For another team:

```toml
[[teams]]
alias = "search"
models = ["chat-small", "embed"]  # declared model groups
rpm_limit = 60                    # optional: requests per minute, for the whole team
max_budget = 10.0                 # optional: dollars, at the model groups' prices (made up for Ollama's)

[[teams.members]]
name = "alice"
models = ["chat-small"]           # optional: a subset of the team's; all of them when left out
rpm_limit = 20                    # optional, and within the team's, like max_budget
```

- **Every team and member gets a key.** `setup teams` saves the team key to the platform's [credentials](#credentials) as `LITELLM_KEY_SEARCH`, and alice's as `LITELLM_KEY_SEARCH_ALICE`. On the gateway, alice is the user `search/alice`, a member of that team only; `chat --as search/alice` talks through her key. `connect` gives each of her tools a key of its own ([Connecting your own tools](connect.md#the-key)).
- **A team's limits are shared.** Its team key and its members' keys draw on the same requests per minute and the same budget. A member's own limits narrow their key further.
- **`setup teams` adds and updates, and only reports what it would remove.** Teams and members the gateway has but the file doesn't (dropped from it, or made in the LiteLLM UI) are listed; `setup teams --prune` asks, then deletes them and their keys, along with the users and credentials it made for them (`--yes` skips the question, but not the one about another machine's lab config).

### Strict, and versioned

- **Reading is strict.** An unknown key or a wrong type is an error naming the file and the key, so a typo never silently falls back to a default.
- **Files keep working across versions.** A file written for an older llm-bonsai is upgraded in memory, and `config show --format toml` prints it in the current version for you to save. A file from a newer llm-bonsai is refused.

## The host config

`host.toml`, in the lab host's lab home, describes the machine that runs the platform ([ADR 0003](adr/0003-lab-host-and-workstation.md)). Only `setup cluster`, on the lab host, applies it. A workstation needs no copy.

```bash
llm-bonsai config init --host   # writes host.toml, commented, with every default
llm-bonsai config show          # on the lab host: each setting next to what the cluster runs
```

It starts with `version = 1`, like the lab config, and is read as strictly.

### Cluster

```toml
[cluster]                   # what minikube gets
cpus = 6
memory_gib = 14             # a cap, not a reservation: the platform peaks around 9.5 GiB
disk_gb = 40
```

- **It applies to a new cluster.** minikube sizes its node only when it creates it. After a change: `teardown --cluster`, `setup cluster`, then `setup all`.
- **Preflight follows it.** A smaller cluster on a smaller machine passes with matching checks.
- On Linux, minikube's docker driver enforces only the memory, as a cap. The CPUs and disk are recorded as asked.

### Publish

```toml
[publish]                   # leave it out for local exposure: nothing published
domain = "192-168-1-20.sslip.io"
https = 8443                # every page, over HTTPS
kubernetes = 16443          # the Kubernetes API, for workstations
```

With `[publish]`, the lab host publishes the platform to your network: every page on `https://<page>.<domain>:<https>`, and the Kubernetes API on `https://<domain>:<kubernetes>`. [Installing](install.md#a-lab-host-and-a-workstation) walks through it.

- **`domain` has no default.** Every machine that uses the platform must resolve it, and every name under it, to the lab host ([picking one](install.md#2-pick-a-domain)). `localhost` and IP addresses are refused.
- **The ports apply to a new cluster.** Docker publishes them only when minikube creates the cluster.
- **A new domain applies without a new cluster.** Run `setup cluster` to record it, then `setup all` ([changing the domain](install.md#changing-the-domain)).

### What the cluster records

`setup cluster` writes what the cluster runs to the ConfigMap `kube-system/llm-bonsai-host`: the memory cap and the published ports as Docker shows them, and the rest as `host.toml` asks. Workstations build their URLs from it. `status` and `config show` print it.

On an existing cluster, `setup cluster` warns about what `host.toml` asks for and the cluster lacks, and records what the cluster really has. `config show` on the lab host marks the difference.

## Keeping to itself

- **Its own cluster.** The platform runs in its own minikube profile and kube context, both named `llm-bonsai`. Every `kubectl` and `helm` call the CLI makes names that context, so your other clusters are never touched.
- **Another context.** `LLM_BONSAI_CONTEXT` points the CLI at another context, and at the minikube profile of the same name, which is the one `setup cluster` creates and `teardown --cluster` deletes.
- **Another machine's platform.** A lab home with a `kubeconfig` in it (written by [`join`](install.md#6-on-the-workstation-join)) makes every call use that file instead of kubectl's own, so it never reaches the clusters in your `~/.kube/config`.
- **Plain `kubectl` works too.** `setup cluster` makes `llm-bonsai` kubectl's current context, which the `kubectl` commands in these docs assume.
- **Only its own namespaces.** `teardown` won't empty a namespace the platform didn't create.
