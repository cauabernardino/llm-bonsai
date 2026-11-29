# Configuration

Everything works without configuration. This page covers where the lab keeps its files, how to change its domain and ports, and how it stays out of your other clusters.

## Lab home

The CLI ships its Helm values and manifests inside the package, so an installed `llm-bonsai` needs no checkout. Two files live outside it, in the **lab home**:

- `.env`: the lab's credentials, random dev values written once by `setup secrets` and kept on re-runs (`.env.example` lists them);
- `bonsai.toml`: your [lab config](#the-lab-config), if you write one.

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

```toml
version = 1                 # the file's schema version

[access]
domain = "localhost"        # the host name the web pages are reached on

[access.ports]              # the local ports `llm-bonsai ui` serves each page on
langfuse = 3000
gateway = 4000
prometheus = 9090
```

- **The domain must resolve to this machine.** `ui` forwards ports on loopback only, so use `localhost`, a `*.localhost` name (browsers resolve those themselves), or a name mapped to `127.0.0.1` in `/etc/hosts`. `config show` and `ui` warn when it points elsewhere. Reaching the lab from other machines is planned separately ([ADR 0001](adr/0001-local-first-network-later.md)).
- **Langfuse only accepts logins on the URL it was installed with.** After changing the domain or Langfuse's port, run `llm-bonsai setup langfuse`. `ui` warns until you do.
- **Reading is strict.** An unknown key or a wrong type is an error naming the file and the key, so a typo never silently falls back to a default.
- **Files keep working across versions.** A file written for an older llm-bonsai is upgraded in memory, and `config show --format toml` prints it in the current version for you to save. A file from a newer llm-bonsai is refused.

## Keeping to itself

- **Its own cluster.** The lab runs in its own minikube profile and kube context, both named `llm-bonsai`. Every `kubectl` and `helm` call the CLI makes names that context, so your other clusters are never touched.
- **Another context.** `LLM_BONSAI_CONTEXT` points the CLI at another context, and at the minikube profile of the same name, which is the one `setup cluster` creates and `teardown --cluster` deletes.
- **Plain `kubectl` works too.** `setup cluster` makes `llm-bonsai` kubectl's current context, which the `kubectl` commands in these docs assume.
- **Only its own namespaces.** `teardown` won't empty a namespace the lab didn't create.
