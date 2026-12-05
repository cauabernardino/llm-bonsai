# Using the platform yourself

The probes show one thing each. This page is for poking at the platform directly: chatting with the model, managing Ollama's models, calling the gateway, reading its usage, writing your own eval suites, and querying its metrics. The URLs are the defaults with local exposure, where `llm-bonsai ui` forwards the pages to `localhost`; [the lab config](configuration.md#the-lab-config) moves their ports. With network exposure, use the URLs `ui` lists instead, `https://gateway.<domain>:<port>` and so on, and trust `ca.crt` from the lab home ([Installing, step 8](install.md#6-trust-the-ca)).

## Chat with the model

```
$ llm-bonsai chat --system "You are a concise assistant."
Model     chat-small, through the gateway as lab/jane
Session   http://localhost:3000/project/llm-bonsai/sessions/chat-b3a7bb48 (`llm-bonsai ui` first)
Commands  /reset, /exit, /help

                                                                            you
                           My name is Ana and I like bonsai trees. Reply in one
                                                                      sentence.

 chat-small
 Ana enjoys cultivating bonsai trees, a fascinating hobby that involves shaping
 miniature trees to artful forms.
 4.7s · first token 2.15s · 21 tokens

                                                                            you
                                                               What is my name?

 chat-small
 Your name is Ana.
 1.0s · first token 0.40s · 6 tokens
```

You type at a `›` prompt; what you send moves to the right, and each reply comes under the model group that answered it. Replies stream token by token, rendered as Markdown: headings, lists, tables and highlighted code blocks. A reply taller than the terminal shows its top while it streams, then prints whole. The gateway and the model are stateless, so the CLI keeps the history and resends it every turn. `/reset` (or `/clear`) drops it and the model forgets.

- Ctrl-C stops a reply; `/exit`, `/quit`, `exit` or Ctrl-D leaves.
- Anything starting with `/` is a command and never reaches the model.
- Keys you press while a reply streams aren't echoed into it; they show up at the next prompt.
- Each turn is a normal request with your own key: the lab config's first member, `lab/<you>` from `config init`. It counts against that team's limits and budget. `--as` picks another [team or member](configuration.md#teams), or a probe team such as `support-bot`, which is also the default when the lab config has no members. Langfuse and the gateway see that team or member as the user, and the whole conversation as one **Langfuse session** (`metadata.session_id`). `--model` picks another model group; the default is the first chat group the key may use, an Ollama one when it may use any.

## Ollama's models

`models ls` lists what Ollama has on disk, against the model groups that use it; `models ps`, what's loaded now; `models show`, whether a model would fit before you pull it.

```
$ llm-bonsai models ls
 model                     on disk   model groups
 nomic-embed-text:latest   262 MiB   embed
 qwen2.5:1.5b              940 MiB   chat-small

1.2 GiB on disk, of the volume's 5.0 GiB.
$ llm-bonsai models ps
 model                      memory   context   unloads
 qwen2.5:1.5b              1.3 GiB     4,096   in 20 h
 nomic-embed-text:latest   371 MiB     2,048   in 20 h
```

`models rm` deletes one no group uses, and unloads it first if it's in memory. What each loaded model costs, and the `[ollama]` settings that change it, are in [the memory budget](memory.md#ollamas-memory).

### Finding a model

Ollama has no search a command can ask, so browse [ollama.com/library](https://ollama.com/library): filter by what you need (an embedding model, tool use, vision), then open the model's **Tags** page. A tag names a size and a quantization, such as `qwen2.5:3b` or `qwen2.5:3b-instruct-q8_0`; the plain size tag is the `q4_K_M` quantization, the usual pick on a CPU.

Then ask whether it fits, before downloading anything:

```
$ llm-bonsai models show qwen2.5:3b
qwen2.5:3b · no model group uses it

download   1.8 GiB  left to download; 419.0 GiB free on the lab host's disk
loaded    ~2.5 GiB  4.2 GiB with the lab config's models, more than Ollama's
                    2.5 GiB: [ollama] memory_limit = "4608Mi" holds them all
```

It reads the tag's manifest from Ollama's registry, the one `ollama pull` downloads first, from this machine: only the model's name goes out. The download counts only the layers Ollama doesn't have yet, against the free space Ollama's pod sees: minikube doesn't hold a volume to its claimed size, so that's the lab host's disk, shared with the rest of the cluster. The memory is an estimate, the weights × 1.4 measured for the default models, set next to the lab config's own models loaded together; `models ps` shows the real figure once it's loaded. `models pull` checks the disk the same way and refuses a download that wouldn't fit.

To serve it, add a model group that names it to `bonsai.toml` and run `apply`, which pulls it if `models pull` hasn't. Some small models, with their sizes from the registry on 2026-12-05, against the defaults: 2.5 GiB for Ollama, of which `chat-small` and `embed` take 1.6 GiB loaded. The limits come from `models show`'s estimate.

| Model | Kind | Download | With the defaults |
|---|---|---|---|
| `all-minilm` | embed | 44 MiB | fits as it is |
| `qwen2.5:0.5b` | chat | 379 MiB | fits as it is |
| `mxbai-embed-large` | embed | 639 MiB | `memory_limit = "3072Mi"` keeps it loaded too |
| `gemma3:1b` | chat | 769 MiB | `memory_limit = "3072Mi"` |
| `llama3.2:1b`, `qwen3:1.7b` | chat | 1.2–1.3 GiB | `memory_limit = "3584Mi"` |
| `qwen2.5:3b`, `llama3.2:3b` | chat | 1.8 GiB | `memory_limit = "4608Mi"` |
| `phi4-mini` | chat | 2.3 GiB | `memory_limit = "5120Mi"` |
| `gemma3:4b` | chat, vision | 3.1 GiB | `memory_limit = "6656Mi"`, its vision projector included |

Small models rarely drive tool calls well; for an agent through `connect`, a provider's model group is the better fit ([Connect your own tools](connect.md)).

## Talk to the gateway

To point Claude Code, an SDK or a script at the gateway with a key of its own, see [Connecting your own tools](connect.md). The rest of this section calls the gateway by hand.

With local exposure, run `llm-bonsai ui` in another terminal first. With network exposure, use the gateway's and Langfuse's URLs from `ui` instead of `localhost:4000` and `:3000`, with `--cacert`.

```bash
for name in LITELLM_KEY_SUPPORT_BOT LITELLM_MASTER_KEY LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY; do
  export "$name=$(llm-bonsai credentials show "$name")"   # the platform's credentials, from the cluster
done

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

client = OpenAI(base_url="http://localhost:4000/v1", api_key=os.environ["LITELLM_KEY_SUPPORT_BOT"])  # exported above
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

- **Each team lists its keys:** the team key and each member. A key the teams step didn't make shows as an unknown key, and keys the gateway didn't itemise as `other keys`.
- **`--include-probe`** adds the probes' traffic: the probe teams' keys, their throwaway keys, and the master key, which only `probe smoke` sends requests with. `chat --as support-bot` talks as a probe team, so its turns count here too; without `--as`, `chat` uses your own key and shows up by default.
- **`--include-deleted`** adds deleted teams and keys, whose history the gateway keeps. A deleted team is named after its keys and marked `deleted team`.
- **Other views:** `--by model` sums by model group. `--by end-user` sums by the request's `user`: the probes send a run id there, `chat` the team or member it talks as. Requests that name no `user` aren't in it; it says how many. End users are listed under the teams of the keys they used, as those teams are now, and `--team` picks them the same way.
- **Narrowing it:** `--team search` (a team that still exists), `--days 1`, `--since 2026-11-01 --until 2026-11-15`, at most 401 days at once. `--format json` prints the same rows, and what was left out, for a script.
- **Spend lags a few seconds:** the gateway writes it in batches.

## Eval suites

An eval suite is your own set of cases, scored the way `probe eval` scores the support assistant. A suite is one file, `evals/<suite>.toml` in the [lab home](configuration.md#lab-home), and each run is a Langfuse experiment:

```bash
llm-bonsai eval init capitals   # a commented starter: four capital cities
llm-bonsai eval run capitals    # runs it, scores it, links the run in Langfuse
llm-bonsai eval list            # every suite, and what's wrong with a broken file
llm-bonsai eval scorers         # the scorers, the case field each reads, and what it checks
```

```toml
version = 1
scorers = ["exact", "keyword", "judge"]

[prompt]
system = "Answer with the name of the city only, nothing else."
user = "What is the capital of {{input}}?"

[[cases]]
id = "australia"
input = "Australia"
expected = "Canberra"        # exact, and the judge's reference answer
must_mention = ["Canberra"]  # keyword: any one of these
```

- **The target** is a chat model group with the suite's `[prompt]` (`target.model`, the default chat one if unset), or the built-in support assistant (`target.assistant = "baseline"` or `"strict"`, without a `[prompt]`).
- **Scorers:**
  - `keyword` passes an answer that mentions one of `must_mention`.
  - `exact` passes one that is `expected`, ignoring case, spacing and surrounding punctuation.
  - `regex` passes one in which `pattern` is found; `(?i)` ignores case.
  - `judge` asks a model group (`judge_model`, the default chat one if unset) for a rating from 1 to 5. The run counts replies that aren't a single number. Without a `rubric`, it rates whether the answer gives the same facts as `expected`, which every case then needs.

  Each of the first three grades only the cases that set its field, so a format check can cover a few cases; the judge grades them all. A case field no listed scorer reads is an error, so a typo can't go unscored. The run warns when the judge would grade its own answers.
- **Iterating is editing the file and running it again.** A changed prompt, model group or `max_tokens` becomes a new version of the Langfuse prompt `eval-<suite>`, a changed case updates its dataset item, and a removed case is archived, so earlier runs keep it. The run says what it changed, then links the comparison with the suite's previous run. For example, asking the capitals suite for "a full sentence" leaves `keyword` at 4 of 4 and the judge at a mean of 5.0, and drops `exact` to 0.
- **`--as TEAM[/MEMBER]`** picks whose key answers and judges (the lab config's first member by default, like `chat`). The run is that key's traffic, counted against its limits and budget; a model target's requests also name it as the end user.
- **It exits with 1** when a case fails to run, such as a timeout. A judge call that fails leaves that case unrated, and the run says so, without failing.

## Metrics

The gateway serves Prometheus metrics on `/metrics`, and only an admin key may read them:

```bash
curl -sL -H "Authorization: Bearer $LITELLM_MASTER_KEY" localhost:4000/metrics | grep '^litellm_'
```

For the same metrics over time, turn on the optional Prometheus pod with `[prometheus] enabled = true` in the lab config and `llm-bonsai apply`, run `llm-bonsai ui`, and paste these into Prometheus → Query:

| Question | PromQL |
|---|---|
| Requests per second, by team, model and status | `sum by (team_alias, requested_model, status_code) (rate(litellm_proxy_total_requests_metric_total{route="/v1/chat/completions"}[5m]))` |
| Spend per key in the last hour (fake prices) | `sum by (api_key_alias) (increase(litellm_spend_metric_total[1h]))` |
| Fallbacks, from which model group to which | `sum by (requested_model, fallback_model) (litellm_deployment_successful_fallbacks_total)` |
| p95 end-to-end latency per model group | `histogram_quantile(0.95, sum by (le, model_group) (rate(litellm_request_total_latency_metric_bucket[5m])))` |
| How many series the gateway exports | `count({job="litellm"})` |

`rate` and `increase` only see traffic inside their window, so run `llm-bonsai probe smoke` a couple of times first. Over an idle window the quantile is `NaN`.
