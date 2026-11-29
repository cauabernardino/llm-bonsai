# Using the lab yourself

The probes show one thing each. This page is for poking at the lab directly: chatting with the model, calling the gateway, and querying its metrics. The URLs are the defaults; [the lab config](configuration.md#the-lab-config) moves them.

## Chat with the model

```
$ llm-bonsai chat --system "You are a concise assistant."
Model     chat-small, through the gateway as support-bot
Session   http://localhost:3000/project/llm-bonsai/sessions/chat-b3a7bb48 (`llm-bonsai ui` first)
Commands  /reset, /exit, /help

you My name is Ana and I like bonsai trees. Reply in one sentence.
model Ana enjoys cultivating bonsai trees, a fascinating hobby that involves shaping miniature trees to artful forms.
4.7s · first token 2.15s · 21 tokens

you What is my name?
model Your name is Ana.
1.0s · first token 0.40s · 6 tokens
```

Replies stream token by token. The gateway and the model are stateless, so the CLI keeps the history and resends it every turn. `/reset` (or `/clear`) drops it and the model forgets.

- Ctrl-C stops a reply; `/exit`, `/quit`, `exit` or Ctrl-D leaves.
- Anything starting with `/` is a command and never reaches the model.
- Keys you press while a reply streams aren't echoed into it; they show up at the next prompt.
- Each turn is a normal request with the support-bot key, so it counts against that team's limits and budget. `--as search` or `--as search/alice` chats with the key of a [team or member](configuration.md#teams) from the lab config instead. Langfuse and the gateway see that team or member as the user, and the whole conversation as one **Langfuse session** (`metadata.session_id`). `--model` picks another model group; the default is the first chat group the key may use.

## Talk to the gateway

With `llm-bonsai ui` running in another terminal:

```bash
set -a; . ~/.config/llm-bonsai/.env; set +a   # load the keys (./.env in a checkout); sourcing strips their quotes

curl localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT" -H 'Content-Type: application/json' \
  -d '{"model":"chat-small","user":"alice","metadata":{"tags":["experiment-1"]},
       "messages":[{"role":"user","content":"Tell me a joke"}]}'

curl localhost:4000/v1/models -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT"     # what this key may use
curl localhost:4000/team/list -H "Authorization: Bearer $LITELLM_MASTER_KEY"          # spend per team
curl -u "$LANGFUSE_PUBLIC_KEY:$LANGFUSE_SECRET_KEY" \
  "localhost:3000/api/public/v2/observations?type=GENERATION&userId=alice&fields=core,basic,usage,model"
```

The OpenAI `user` field becomes the Langfuse user id, which is why the last query finds `alice`.

From Python it's the plain OpenAI SDK:

```python
import os

from openai import OpenAI

client = OpenAI(base_url="http://localhost:4000/v1", api_key=os.environ["LITELLM_KEY_SUPPORT_BOT"])  # .env sourced above
client.chat.completions.create(
    model="chat-small",
    messages=[{"role": "user", "content": "Tell me a joke"}],
    user="alice",
    extra_body={"metadata": {"tags": ["experiment-1"]}},  # or {"cache": {"use-cache": True}} to opt into the cache
)
```

## Usage

`llm-bonsai usage` adds up the gateway's requests, tokens and spend over UTC days, the last 7 by default. It counts your teams' traffic, and says what it left out:

```
$ llm-bonsai usage
 team / key     requests   failed   in   out     spend
 search                2        0   81    23   $0.0127
   search/joe          2        0   81    23   $0.0127
 total                 2        0   81    23   $0.0127
Not shown: 226 requests ($1.35) from the probe teams and the master key (--include-probe); 15 requests ($0.0566) from deleted teams and keys (--include-deleted).
```

- **Each team lists its keys:** the team key and each member. A key `setup teams` didn't make shows as an unknown key, and keys the gateway didn't itemise as `other keys`.
- **`--include-probe`** adds the probes' traffic: the probe teams' keys, their throwaway keys, and the master key, which only `probe smoke` sends requests with. `chat` without `--as` talks as `support-bot`, a probe team, so its turns count here too.
- **`--include-deleted`** adds deleted teams and keys, whose history the gateway keeps. A deleted team is named after its keys and marked `deleted team`.
- **Other views:** `--by model` sums by model group. `--by end-user` sums by the request's `user`: the probes send a run id there, `chat` the team or member it talks as. Requests that name no `user` aren't in it; it says how many. End users are listed under the teams of the keys they used, as those teams are now, and `--team` picks them the same way.
- **Narrowing it:** `--team search` (a team that still exists), `--days 1`, `--since 2026-11-01 --until 2026-11-15`, at most 401 days at once. `--json` prints the same rows, and what was left out, for a script.
- **Spend lags a few seconds:** the gateway writes it in batches.

## Metrics

The gateway serves Prometheus metrics on `/metrics`, and only an admin key may read them:

```bash
curl -sL -H "Authorization: Bearer $LITELLM_MASTER_KEY" localhost:4000/metrics | grep '^litellm_'
```

For the same metrics over time, install the optional Prometheus pod with `llm-bonsai setup prometheus`, run `llm-bonsai ui`, and paste these into Prometheus → Query:

| Question | PromQL |
|---|---|
| Requests per second, by team, model and status | `sum by (team_alias, requested_model, status_code) (rate(litellm_proxy_total_requests_metric_total{route="/v1/chat/completions"}[5m]))` |
| Spend per key in the last hour (fake prices) | `sum by (api_key_alias) (increase(litellm_spend_metric_total[1h]))` |
| Fallbacks, from which model group to which | `sum by (requested_model, fallback_model) (litellm_deployment_successful_fallbacks_total)` |
| p95 end-to-end latency per model group | `histogram_quantile(0.95, sum by (le, model_group) (rate(litellm_request_total_latency_metric_bucket[5m])))` |
| How many series the gateway exports | `count({job="litellm"})` |

`rate` and `increase` only see traffic inside their window, so run `llm-bonsai probe smoke` a couple of times first. Over an idle window the quantile is `NaN`.
