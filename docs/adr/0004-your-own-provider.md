---
status: accepted (2026-12-02); reverses the rule that the lab never takes a paid API key
---

# Your own provider's models, next to Ollama's

> Since 0.4, `apply` runs what the `setup <step>` commands did, `host check`/`host up` replace `setup preflight`/`setup cluster`, and `host down` replaces `teardown --cluster`. This record keeps the commands of its day.

Until now the lab took no paid API keys: every model group was served by Ollama, and the budgets ran on made-up prices. That kept it free and offline, but costs were a fiction. A budget ran out because the lab config said a token cost $0.0002, not because anyone paid. Langfuse's costs and `usage`'s spend showed the same invented numbers.

**Decision.** A model group may name a provider, a model and the credential holding your key (`provider`, `model`, `key`). The gateway sends its requests there, and LiteLLM prices them from its own list of every provider's prices. Spend, budgets and Langfuse's costs then show money a provider really charged.

**What keeps it safe to have:**

- **Nothing needs it.** The defaults (the probes, the probe teams, the eval judge) are always the first Ollama group of each kind. The lab config is refused without an Ollama chat and embed group. A provider's group is used only where someone names it.
- **The key lives in the gateway only.** It's a credential in the cluster, like the lab's own, set at a prompt so it never reaches shell history. `setup litellm` copies only the keys the model groups name into the gateway's environment; its config names the variable, not the value. A checksum of the keys on the gateway's pod makes Helm restart it when one changed; that 16-character hash is the only trace of a key outside the Secrets. Clients hold the gateway's keys, never the provider's.
- **Budgets are the brake.** `setup teams` warns about a team that may use a provider's group without a `max_budget`.

**We rejected:**

- **Prices in the lab config for providers too.** They would drift from what the provider charges. LiteLLM's list is maintained, and what the gateway already uses.
- **A single LiteLLM model string (`openai/gpt-5-mini`).** Separate fields let the lab config check each one, and say which credential to set.
- **Providers that need more than one key** (Bedrock, Vertex, Azure). They take regions, projects or deployments. They can come later, with fields of their own.
