# Configuration

Everything works without configuration. This page covers where the lab keeps its files, how to change its domain, ports, models and teams, and how it stays out of your other clusters. Eval suites live in the lab home too, and have [their own page](using-the-lab.md#eval-suites).

## Lab home

The CLI ships its Helm values and manifests inside the package, so an installed `llm-bonsai` needs no checkout. Two files live outside it, in the **lab home**:

- `.env`: the lab's credentials, random dev values written once by `setup secrets` and kept on re-runs ([`.env.example`](../.env.example) in the repository lists them);
- `bonsai.toml`: your [lab config](#the-lab-config), if you write one;
- `evals/`: your [eval suites](using-the-lab.md#eval-suites), one `.toml` file each, once `eval init` writes the first;
- with [network exposure](#network-access), `ca.crt`, the lab's CA, and on other machines a `kubeconfig` that reaches the lab host.

The lab home is **`~/.config/llm-bonsai/`** (or `$XDG_CONFIG_HOME/llm-bonsai/`), unless `$LLM_BONSAI_HOME` points elsewhere. That's the same whether the CLI is installed or run from a checkout with `uv run`. When developing, point `LLM_BONSAI_HOME` at the checkout or a folder of your own ([dev loop](../CONTRIBUTING.md#dev-loop)).

**A different lab home means a different `.env`.** New passwords for a running lab wouldn't match its databases, so `setup secrets` refuses to generate them while the lab's Secrets exist (`--force` overrides).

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

- **Whether other machines reach the pages is the lab host's to say,** in its [host config](#lab-host-and-workstation). Until it publishes the lab, exposure is local.
- **With local exposure, the domain must resolve to this machine.** `ui` forwards ports on loopback only, so use `localhost`, a `*.localhost` name (browsers resolve those themselves), or a name mapped to `127.0.0.1` in `/etc/hosts`. `config show` and `ui` warn when it points elsewhere.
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

## Lab host and workstation

A lab has two sides, which may be one machine or two ([ADR 0003](adr/0003-lab-host-and-workstation.md)):

- **The lab host** runs the cluster. Its **host config**, `host.toml` in its lab home, says how big the cluster is and what it publishes to the network. Only `setup cluster` on the lab host applies it.
- **The workstation** is where you work from. Its lab config, `bonsai.toml`, describes the lab: domain, model groups, teams. Every other `setup` step applies it over the Kubernetes API.

On one machine, both files sit in the same lab home, and everything works as before.

```bash
llm-bonsai config init --host   # writes host.toml, commented, with every default
```

```toml
[cluster]                   # what minikube gets: a cap, not a reservation
cpus = 6
memory_gib = 14
disk_gb = 40

[publish]                   # leave it out for local exposure
https = 8443                # every page, over HTTPS
kubernetes = 16443          # the Kubernetes API, for workstations
```

- **The cluster records what it runs.** `setup cluster` writes the cluster's size and published ports, as Docker shows them, to the ConfigMap `kube-system/llm-bonsai-host`. Workstations build their URLs from it, so they need no copy of `host.toml`. `status` and `config show` print it.
- **`host.toml` applies to a new cluster.** Docker publishes ports, and minikube sizes its node, only when the cluster is created. After a change: `teardown --cluster`, `setup cluster`, then `setup all`. On an existing cluster, `setup cluster` warns about what `host.toml` asks for and the cluster lacks, and records what the cluster really has.
- **Preflight follows `[cluster]`.** A smaller cluster on a smaller machine passes with matching checks.

## Network access

With `[publish]` in the lab host's `host.toml`, you use the lab, and manage it, from other machines on the same network. [ADR 0002](adr/0002-network-exposure.md) records why it works this way.

What other machines get:

| Page | URL | Log in with |
|---|---|---|
| Langfuse | `https://langfuse.<domain>:8443` | `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` |
| LiteLLM | `https://gateway.<domain>:8443/ui` | `admin` / `LITELLM_MASTER_KEY` |
| The gateway's API | `https://gateway.<domain>:8443/v1` | a team or member key |
| Prometheus | `https://prometheus.<domain>:8443` | `admin` / `PROMETHEUS_PASSWORD` (basic auth at the ingress) |
| The Kubernetes API | `https://<domain>:16443` | the client certificate `config export` writes |

**Set it up on the lab host:**

1. Pick a domain that every machine resolves to the lab host, its subdomains included:
   - a name in your network's DNS, with a wildcard for its subdomains;
   - the domain itself (the Kubernetes API) and `langfuse.`, `gateway.` and `prometheus.<domain>` in each machine's `/etc/hosts`;
   - or, with no setup at all, [sslip.io](https://sslip.io): `192-168-1-20.sslip.io` and every name under it resolve to `192.168.1.20`.

   `localhost` and IP addresses are refused.
2. The domain goes in `bonsai.toml`, and `[publish]` in `host.toml`:

   ```toml
   [access]                          # bonsai.toml
   domain = "192-168-1-20.sslip.io"
   ```

   ```toml
   [publish]                         # host.toml
   https = 8443
   kubernetes = 16443
   ```

3. **A new cluster.** Docker publishes the HTTPS and Kubernetes ports only when minikube creates the cluster, so an existing lab must be recreated, and its data is lost:

   ```bash
   llm-bonsai teardown --cluster
   llm-bonsai setup cluster && llm-bonsai setup all    # setup all includes `setup ingress`
   ```

   On a cluster that doesn't publish them, `setup cluster` warns and records that it publishes nothing. On Linux, Docker opens them around ufw and firewalld, so use network exposure only on a network you trust.

**What `setup ingress` installs:**

- **Traefik**, in the `ingress` namespace, serving the HTTPS port only.
- **The lab's CA** in cert-manager, with a certificate it signs for the three hosts. The CA is saved as `ca.crt` in the lab home.
- **An Ingress per page**, and basic auth in front of Prometheus, which has no login of its own. Its password is generated into `.env` as `PROMETHEUS_PASSWORD`.

Langfuse and the gateway keep their own logins and keys. `teardown` keeps Traefik and the CA, so clients go on trusting the same CA after a rebuild.

**Trust the CA** on every machine that opens the pages. It may only sign names under your domain, but it's still safer to trust it in one browser profile, or per program, than system-wide. Programs take it directly:

```bash
curl --cacert ca.crt https://gateway.<domain>:8443/v1/models -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT"
SSL_CERT_FILE=ca.crt python my_app.py    # the OpenAI SDK, through httpx
```

**Manage it from another machine.** On the lab host:

```bash
llm-bonsai config export ~/bonsai-remote    # a new lab home: kubeconfig, .env, bonsai.toml, evals/, ca.crt
scp -r ~/bonsai-remote laptop:
```

On the other machine, with `llm-bonsai`, `kubectl` and `helm` installed:

```bash
export LLM_BONSAI_HOME=~/bonsai-remote
llm-bonsai status && llm-bonsai probe smoke
```

- **The CLI says when the lab is elsewhere.**
  - `status` and `config show` name the lab host and how it's reached.
  - `setup` and the probes say once where they run; the probes add that their timings include the network.
  - `teardown` and `setup teams --prune` name the lab host in their question.
  - When the lab host doesn't answer, you get one message asking whether it's on, awake and on this network.
- **Every kubectl and helm call goes through the exported `kubeconfig`.** It holds the cluster's admin certificate, and the probes' port-forwards travel over the same connection. Copy it only to machines you'd trust with the whole lab.
- **The commands that drive minikube or Docker run only on the lab host:** `setup preflight`, `setup cluster` and `teardown --cluster`. `teardown` works from anywhere, but only on the lab host can it delete what the cluster leaves on its node.
- **The certificate can't be revoked.** It's minikube's admin certificate; if a machine holding it is lost, only a new cluster shuts it out.
- **The context keeps its name.** If the lab host sets `LLM_BONSAI_CONTEXT`, set the same on the other machine.
- **The exported lab home is a copy.** Keys that `setup teams` creates from it are saved in its own `.env`, not the lab host's, and the command ends by naming what it changed there.
- **The exported kubeconfig names the domain.** After changing it, run `setup all` on the lab host (the CA, the certificate, Langfuse's login and the gateway's URL all follow it), trust the new `ca.crt`, then export again.

**Tip: manage the lab host from a browser.** On a Debian or Ubuntu lab host, [Cockpit](https://cockpit-project.org) is a light web admin UI, which saves a desktop's RAM for the lab. It shows services and logs, disks, network, updates, a terminal, and live CPU and memory graphs:

```bash
sudo apt install cockpit     # then open https://<lab host>:9090 and log in with your Linux user
```

- **What it costs.** Cockpit itself runs only while a page is open: systemd starts it when you connect, and it took ~80 MB on the test notebook. Debian's `cockpit` package also installs its recommended modules for disks, network and updates, and their daemons run all the time: udisks2 and NetworkManager took ~35 MB together. NetworkManager leaves the interfaces in `/etc/network/interfaces` alone and shows them as "unmanaged".
- It has its own login and its own self-signed certificate.
- It listens on port 9090, Prometheus's default port for `ui`. That doesn't matter with network exposure, where `ui` forwards nothing. With local exposure on the same machine, move one of them: `[access.ports] prometheus = 9091`.

**Back to local:** remove `[publish]` from `host.toml`, then `teardown --cluster`, `setup cluster` and `setup all`. The new cluster publishes nothing; its ingress step removes the Ingresses, and Langfuse and the gateway go back to their local URLs.

## Keeping to itself

- **Its own cluster.** The lab runs in its own minikube profile and kube context, both named `llm-bonsai`. Every `kubectl` and `helm` call the CLI makes names that context, so your other clusters are never touched.
- **Another context.** `LLM_BONSAI_CONTEXT` points the CLI at another context, and at the minikube profile of the same name, which is the one `setup cluster` creates and `teardown --cluster` deletes.
- **Another machine's lab.** A lab home with a `kubeconfig` in it (from [`config export`](#network-access)) makes every call use that file instead of kubectl's own, so it never reaches the clusters in your `~/.kube/config`.
- **Plain `kubectl` works too.** `setup cluster` makes `llm-bonsai` kubectl's current context, which the `kubectl` commands in these docs assume.
- **Only its own namespaces.** `teardown` won't empty a namespace the lab didn't create.
