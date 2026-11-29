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
