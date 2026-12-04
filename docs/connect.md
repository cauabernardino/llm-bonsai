# Connecting your own tools

The gateway answers OpenAI's API and Anthropic's Messages API (`/v1/messages`, streamed or not). So Claude Code, the OpenAI and Anthropic SDKs, and any tool that speaks either can use the platform's model groups, with a key of their own, under a team's limits. Their requests show up in `usage` and in Langfuse like any other.

`llm-bonsai connect TOOL` prints what the tool needs as `export` lines. Its notes go to stderr, so you can `eval` the output:

```console
$ eval "$(llm-bonsai connect claude-code --model chat-glm)"
a new key for claude-code, connect/claude-code/lab/jane, saved as LITELLM_KEY_LAB_JANE_CLAUDE_CODE
claude-code uses chat-glm through the gateway as lab/jane; `usage` shows it as lab/jane via claude-code
$ claude
```

The variables last as long as that shell. Run `connect` again in a new one: it reuses the key.

## The tools

| `TOOL` | For | Variables |
|---|---|---|
| `claude-code` | Claude Code, and the Anthropic SDKs | `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and the model group in `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL` |
| `openai` | the OpenAI SDKs and tools built on them | `OPENAI_BASE_URL` (the gateway's URL with `/v1`), `OPENAI_API_KEY` |
| `env` | your scripts | both sets |

- **Claude Code** sends the key as a Bearer token (`ANTHROPIC_AUTH_TOKEN`), which it prefers over a claude.ai login, so the shell you `eval` in uses the platform and nothing else. Every model it can pick, its background tasks (`haiku`) and its subagents' are set to the same model group: the gateway would refuse any other model name. On an Ollama group, `CLAUDE_CODE_DISABLE_THINKING=1` is set too ([below](#which-model-group)).
- **Other OpenAI-compatible tools** take the same two values, the base URL and the key. Ones that don't read `OPENAI_BASE_URL` and `OPENAI_API_KEY` have a setting for each in their own config; use the values `connect openai` prints. Name the model group as the model.

`--as TEAM[/MEMBER]` picks whose limits the key gets, as in `chat`: the lab config's first member by default. `--model` picks the model group.

## The key

Each tool gets a key of its own, per team or member. The first `connect` makes it:

- **In the holder's team, with the holder's models and limits.** A team's limits are shared by all its keys, so a team's tool key draws on the same budget. A member's limits apply to each of their keys on its own, so a member with a $1 budget and two tools can spend $1 through each; the team's limits still cap them all.
- **Saved in the platform's [credentials](configuration.md#credentials)** as `LITELLM_KEY_<TEAM>[_<MEMBER>]_<TOOL>`, with the alias `connect/<tool>/<team>[/<member>]` on the gateway. Every machine that drives the platform gets the same key.
- **Kept up to date:** `setup teams` (and `apply`) gives tool keys their holder's models and limits as the lab config now has them, so a model group or budget taken from a member is taken from their tools too. Running `connect` again does the same, and reuses the key.

`usage` lists the key under its team as `<holder> via <tool>`, such as `lab/jane via claude-code`, and Langfuse tags each request with `user_api_key_alias:connect/claude-code/lab/jane`.

`llm-bonsai connect claude-code --revoke` deletes the key, even for a holder no longer in the lab config. Removing the member, or the team, from the lab config and running `setup teams --prune` deletes their tool keys with them. `setup teams` doesn't list tool keys, and never makes one.

## Which model group

`--model` defaults to the first chat model group the key may use, an Ollama one if it may use any, as in `chat`: a provider's costs real money, so it's used only when you name it.

For an agent such as Claude Code, name a provider's group. Claude Code sends its instructions and tool definitions with every request. Asked "What is 2+2?", it sent Ollama a prompt of 10,509 tokens, and Ollama cut it to the 2,050 that fit its context window (`truncating input prompt` in its log), so the model never saw most of the instructions or any of the tools. Asked to read a file with its Read tool, `qwen2.5:1.5b` (the default `chat-small`) answered with a greeting and never called the tool. `connect claude-code` warns when the model group is Ollama's.

With an Ollama group, Claude Code also runs without extended thinking. It asks for thinking on every request, LiteLLM passes that on, and Ollama refuses it for a model that can't think: `HTTP 400 "qwen2.5:1.5b" does not support thinking`.

A provider's group spends your money with every request. Give each team that may use one a `max_budget` ([teams](configuration.md#teams)), and `usage` shows what each tool spent.

## Reaching the gateway

- **With local exposure,** the gateway's URL is `http://localhost:4000` (the lab config's `[ports]`), which answers only while `llm-bonsai ui` runs on the same machine. `connect` says so.
- **With network exposure,** it's `https://gateway.<domain>:<port>`, signed by the platform's CA. `connect` saves the CA from the cluster to the lab home as `ca.crt`, and sets both variables clients read to trust it, whatever the tool:
  - `NODE_EXTRA_CA_CERTS` (Claude Code and other Node tools) points at `ca.crt`. Node adds it to the CAs it trusts.
  - `SSL_CERT_FILE` (Python's `httpx`, which the OpenAI and Anthropic SDKs use, and OpenSSL) points at `ca-bundle.pem`, the public CAs plus the platform's. `SSL_CERT_FILE` replaces the CAs a client trusts, so with `ca.crt` alone every other HTTPS call from that shell would fail. It still replaces your system's CAs: behind a proxy that inspects TLS with a CA of its own, other Python and OpenSSL clients in that shell fail. Build a bundle of your own with both CAs and set `SSL_CERT_FILE` to it after the `eval`: `connect` rewrites `ca-bundle.pem` each time it runs.

## From the SDKs

After `eval "$(llm-bonsai connect env)"`, the SDKs find the gateway and the key on their own:

```python
from anthropic import Anthropic
from openai import OpenAI

OpenAI().chat.completions.create(model="chat-small", messages=[{"role": "user", "content": "Hi"}])
Anthropic().messages.create(model="chat-small", max_tokens=200, messages=[{"role": "user", "content": "Hi"}])
```

The gateway also answers `/v1/messages/count_tokens`, with LiteLLM's own estimate (`"litellm_count_source": "local_estimate"`).
