# llm-bonsai

A small but real GenAI platform (gateway, self-hosted models, tracing and evals) that runs in a local Kubernetes cluster, built and examined by one CLI.

## The platform

**Platform**:
One running installation of llm-bonsai in its own cluster context: the gateway, its models, tracing and evals. Small in scale, but a platform. The older word survives in three terms (lab host, lab home, lab config) and in the team `lab`, which is what the platform serves.
_Avoid_: lab (on its own), environment, deployment, stack

**Lab host**:
The machine that runs a platform's cluster. With network exposure, other machines use and manage the platform through it. A workstation reaches it over SSH for the `host` commands, through the SSH target that `host add` or `join` recorded.
_Avoid_: server, node (that is Kubernetes')

**Workstation**:
The machine you work from: it holds the lab config and drives the platform over the Kubernetes API, with a certificate of its own that `join` issues and `workstations remove` revokes. On one machine, the lab host is its own workstation.
_Avoid_: controller (that's Kubernetes'), client, remote

**Host config**:
The lab host's `host.toml`: how big its cluster is, whether it gets the GPU, and what it publishes to the network on which domain. It stays on the lab host, where `host up` applies it and records what it ran in the cluster for workstations.
_Avoid_: machine config, cluster config

**Lab home**:
The directory holding a machine's files for a platform: its lab config, eval suites, host config on the lab host, and kubeconfig and the lab host's SSH target (`lab-host`) on a workstation.
_Avoid_: config dir, workspace

**Shared lab config**:
The `bonsai.toml` last applied to the platform, from whichever workstation, kept in the cluster with who applied it. `config pull` takes it into a lab home.
_Avoid_: remote config, synced config

**Apply**:
Installing the platform, or bringing it up to date, by running each step that's new or whose inputs changed since it last ran (`llm-bonsai apply`). Each step records what it applied in the cluster, so a new cluster gets every step and an unchanged platform none.
_Avoid_: sync, deploy, reconcile (in output)

**Credentials**:
The platform's passwords and keys: one Secret in the cluster, `kube-system/llm-bonsai-credentials`, shared by every machine that drives the platform. `credentials backup` copies them to a file.
_Avoid_: secrets (those are Kubernetes'), .env

**Lab config**:
The user's hand-written description of their platform: its model groups, teams, and the local ports `ui` serves pages on. When it is absent, the built-in defaults apply.
_Avoid_: settings, values

**Component**:
One installable piece of the platform, such as the gateway, Ollama or Langfuse, and the pods that run it. It is not a Kubernetes Service, which is one of the objects a component installs.
_Avoid_: app, release

**Domain**:
The host name other machines reach a published platform on, set in the host config's `[publish]`; each page has a host under it, such as `langfuse.<domain>`. With local exposure it is `localhost`.
_Avoid_: hostname, URL, base URL

**Exposure**:
Who can reach the platform's web pages. With local exposure, only this machine, through port-forwards on loopback. With network exposure, other machines too, through an ingress over HTTPS. The lab host decides it: `[publish]` in its host config.
_Avoid_: mode, visibility

## The gateway

**Gateway**:
The single OpenAI-compatible endpoint every model request goes through.
_Avoid_: proxy, router, LiteLLM (that is the implementation)

**Model group**:
A name clients ask the gateway for, which maps to one or more backend models.
_Avoid_: model, deployment, alias

**Provider**:
A company serving models over the internet (OpenAI, Anthropic, Mistral, …) that a model group can send its requests to, with your own key, at its real prices.
_Avoid_: cloud model, backend

**Default model group**:
The model group used when none is named: the first chat one Ollama serves in the lab config, or the first such embedding one for embeddings. Never a provider's, which costs real money.
_Avoid_: main model, primary model

**Team**:
A group of members that owns keys and shares limits and a budget.
_Avoid_: tenant, org, project

**Probe team**:
A team the platform always creates, with fixed limits that the probes rely on. It is never configured or pruned by the user.
_Avoid_: demo team, test team, default team

**Member**:
A person in a team who holds a key of their own and draws on the team's budget.
_Avoid_: user (on its own), developer, account

**Key**:
A virtual credential issued by the gateway to a team or one of its members. It carries that identity and its own limits.
_Avoid_: token, API key (that means a provider's key)

**Tool key**:
A key `connect` makes for one tool, such as Claude Code, held by a team or member and under their limits, so usage shows what each tool spent.
_Avoid_: connection, integration key

**End user**:
Whoever an application says a request is for, taken from the request's `user` field. The gateway records it but cannot vouch for it.
_Avoid_: user (on its own), customer

**Usage**:
Requests, tokens and spend, attributed to teams and end users over a time window.
_Avoid_: spend (that is only the money part), consumption

## Examining the platform

**Probe**:
A command that does something to the platform and explains, from what it measured, what just happened. `probe smoke` is the pass/fail one.
_Avoid_: demo

**Eval suite**:
A dataset, a target and the scorers that grade the target's answers to it, run as one comparable experiment.
_Avoid_: benchmark, test suite

**Case**:
One input of an eval suite, with what its scorers expect of the answer. In Langfuse it is a dataset item.
_Avoid_: test case, sample, example

**Target**:
What an eval suite asks: a prompt on a model group, or the built-in support assistant.
_Avoid_: system under test, subject

**Scorer**:
One way of grading an answer against a case's expectation, such as a keyword check or an LLM judge.
_Avoid_: evaluator, metric, grader
