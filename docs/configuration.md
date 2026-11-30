# Configuration

Everything works without configuration. This page covers where the lab keeps its files, how to change its domain, ports, models and teams, and how it stays out of your other clusters. Eval suites live in the lab home too, and have [their own page](using-the-lab.md#eval-suites).

## Lab home

The CLI ships its Helm values and manifests inside the package, so an installed `llm-bonsai` needs no checkout. Two files live outside it, in the **lab home**:

- `.env`: the lab's credentials, random dev values written once by `setup secrets` and kept on re-runs ([`.env.example`](../.env.example) in the repository lists them);
- `bonsai.toml`: your [lab config](#the-lab-config), if you write one;
- `evals/`: your [eval suites](using-the-lab.md#eval-suites), one `.toml` file each, once `eval init` writes the first.

The lab home is the first of:

1. `$LLM_BONSAI_HOME`, if set;
2. the checkout, when running from one with `uv run`;
3. `~/.config/llm-bonsai/` (or `$XDG_CONFIG_HOME/llm-bonsai/`), where an installed CLI keeps it.

**A different lab home means a different `.env`.** New passwords for a running lab wouldn't match its databases, so `setup secrets` refuses to generate them while the lab's Secrets exist (`--force` overrides). To drive a lab you built with `uv run` from the installed CLI, `export LLM_BONSAI_HOME=/path/to/llm-bonsai`.

## The lab config

Write a commented starter with every default, then edit it:

```bash
llm-bonsai config init    # writes bonsai.toml in the lab home; never overwrites one
llm-bonsai config show    # each setting, whether the file sets it, and which step applies a change
```

The file starts with `version = 1`, its schema version. Then come its tables, each optional.

### Access

```toml
[access]
domain = "localhost"        # the host name the web pages are reached on

[access.ports]              # the local ports `llm-bonsai ui` serves each page on
langfuse = 3000
gateway = 4000
prometheus = 9090
```

- **The domain must resolve to this machine.** `ui` forwards ports on loopback only, so use `localhost`, a `*.localhost` name (browsers resolve those themselves), or a name mapped to `127.0.0.1` in `/etc/hosts`. `config show` and `ui` warn when it points elsewhere. Reaching the lab from other machines is planned separately ([ADR 0001](adr/0001-local-first-network-later.md)).
- **Langfuse only accepts logins on the URL it was installed with.** After changing the domain or Langfuse's port, run `llm-bonsai setup langfuse`. `ui` warns until you do.

### Models

The gateway's model groups, all served by the lab's Ollama. Declaring `[[models]]` replaces the defaults as a whole:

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

- **The first chat group and the first embed group are the defaults.** The probes, `chat` and the eval judge use them, and so do the probe teams' keys, so the list needs at least one of each.
- **`chat-broken` is always there.** The probes add it: it points at a host that doesn't exist and falls back to the default chat group. It's not a name you can use.
- **Prices are made up on purpose.** Local models cost nothing, and without a price per token no budget could ever run out. `probe limits` needs one on the default chat group, and sizes its budget from it.
- **A bigger model needs more memory.** Raise `memory_limit` with it, and keep the cluster's 14 GiB in mind ([memory budget](memory.md)).
- **After a change,** run `setup ollama` (pulls new models), `setup litellm` (the gateway's list), then `setup teams` (the probe teams' keys follow the defaults). A model you remove stays on Ollama's disk until `teardown`; `config show` lists those.
- **Pulling takes Ollama offline.** The chart replaces the pod and pulls every model before the new one turns Ready, so no model group answers until the download finishes. `setup ollama` gives up after Kubernetes' 10-minute progress deadline; a big model on a slow link may need a second run, which picks up where the download stopped.

### Teams

Teams of your own, next to the probe teams (`payments-ai` and `support-bot`), which always exist and can't be configured:

```toml
[[teams]]
alias = "search"
models = ["chat-small", "embed"]  # declared model groups
rpm_limit = 60                    # optional: requests per minute, for the whole team
max_budget = 10.0                 # optional: made-up dollars, priced by the model groups

[[teams.members]]
name = "alice"
models = ["chat-small"]           # optional: a subset of the team's; all of them when left out
rpm_limit = 20                    # optional, and within the team's, like max_budget
```

- **Every team and member gets a key.** `setup teams` saves the team key to `.env` as `LITELLM_KEY_SEARCH`, and alice's as `LITELLM_KEY_SEARCH_ALICE`. On the gateway, alice is the user `search/alice`, a member of that team only; `chat --as search/alice` talks through her key.
- **A team's limits are shared.** Its team key and its members' keys draw on the same requests per minute and the same budget. A member's own limits narrow their key further.
- **`setup teams` adds and updates, and only reports what it would remove.** Teams and members the gateway has but the file doesn't (dropped from it, or made in the LiteLLM UI) are listed; `setup teams --prune` asks, then deletes them and their keys, along with the users and `.env` entries it made for them (`--yes` skips the question).

### Strict, and versioned

- **Reading is strict.** An unknown key or a wrong type is an error naming the file and the key, so a typo never silently falls back to a default.
- **Files keep working across versions.** A file written for an older llm-bonsai is upgraded in memory, and `config show --format toml` prints it in the current version for you to save. A file from a newer llm-bonsai is refused.

## Keeping to itself

- **Its own cluster.** The lab runs in its own minikube profile and kube context, both named `llm-bonsai`. Every `kubectl` and `helm` call the CLI makes names that context, so your other clusters are never touched.
- **Another context.** `LLM_BONSAI_CONTEXT` points the CLI at another context, and at the minikube profile of the same name, which is the one `setup cluster` creates and `teardown --cluster` deletes.
- **Plain `kubectl` works too.** `setup cluster` makes `llm-bonsai` kubectl's current context, which the `kubectl` commands in these docs assume.
- **Only its own namespaces.** `teardown` won't empty a namespace the lab didn't create.
