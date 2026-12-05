"""The fixed parts of the platform: namespaces, Services, the probes' model group and teams. What the user
configures is in lab_config."""

from enum import StrEnum

from llm_bonsai.models.lab import Component, Service, Team

# Also spelled out in infra/ (namespaces.yaml, the plain manifests, Service hosts in the values files).
GATEWAY_NAMESPACE = "gateway"  # LiteLLM and the state only it uses: Postgres, Valkey
MODELS_NAMESPACE = "models"  # model servers: Ollama
OBSERVABILITY_NAMESPACE = "observability"  # Langfuse and Prometheus
LAB_NAMESPACES = (GATEWAY_NAMESPACE, MODELS_NAMESPACE, OBSERVABILITY_NAMESPACE)
# On what llm-bonsai creates, so `teardown` empties only its own namespaces and finds its own objects.
PART_OF_LABEL = "app.kubernetes.io/part-of"
COMPONENT_LABEL = "app.kubernetes.io/component"
PART_OF = "llm-bonsai"
# Traefik and the platform's CA, with network exposure. Kept by `teardown`, like cert-manager, so clients keep
# trusting the same CA across rebuilds.
INGRESS_NAMESPACE = "ingress"

GATEWAY = Service(namespace=GATEWAY_NAMESPACE, name="litellm", port=4000)
LANGFUSE = Service(namespace=OBSERVABILITY_NAMESPACE, name="langfuse-web", port=3000)
# Optional: `[prometheus] enabled = true` in the lab config.
PROMETHEUS = Service(namespace=OBSERVABILITY_NAMESPACE, name="prometheus", port=9090)
# The project Langfuse's headless init creates.
LANGFUSE_PROJECT_ID = "llm-bonsai"
GATEWAY_POD_LABELS = "app.kubernetes.io/name=litellm,app.kubernetes.io/component=proxy"

# What `status` reports on, in the order it lists them. The selectors are the charts' and manifests' own labels.
COMPONENTS = (
    # The cluster's own: without DNS no Service resolves, and without the provisioner no volume binds.
    Component(name="CoreDNS", namespace="kube-system", selector="k8s-app=kube-dns", step="cluster"),
    Component(
        name="storage-provisioner",
        namespace="kube-system",
        selector="integration-test=storage-provisioner",
        step="cluster",
    ),
    Component(
        name="metrics-server",
        namespace="kube-system",
        selector="k8s-app=metrics-server",
        step="cluster",
        required=False,
    ),
    Component(name="LiteLLM", namespace=GATEWAY_NAMESPACE, selector=GATEWAY_POD_LABELS, step="litellm"),
    Component(name="Postgres", namespace=GATEWAY_NAMESPACE, selector="app=postgres", step="postgres"),
    Component(name="Valkey", namespace=GATEWAY_NAMESPACE, selector="app=valkey", step="valkey"),
    Component(name="Ollama", namespace=MODELS_NAMESPACE, selector="app.kubernetes.io/name=ollama", step="ollama"),
    *(
        Component(name=name, namespace=OBSERVABILITY_NAMESPACE, selector=selector, step="langfuse")
        for name, selector in (
            ("Langfuse web", "app.kubernetes.io/instance=langfuse,app.kubernetes.io/component=web"),
            ("Langfuse worker", "app.kubernetes.io/instance=langfuse,app.kubernetes.io/component=worker"),
            ("Langfuse Postgres", "app.kubernetes.io/instance=langfuse,app.kubernetes.io/name=postgresql"),
            ("Langfuse Redis", "app.kubernetes.io/instance=langfuse,app.kubernetes.io/name=redis"),
            ("SeaweedFS (S3)", "app.kubernetes.io/instance=langfuse,app.kubernetes.io/name=s3"),
            ("ClickHouse", "app=langfuse-clickhouse"),
            ("ClickHouse Keeper", "app=langfuse-keeper"),
        )
    ),
    Component(
        name="Prometheus",
        namespace=OBSERVABILITY_NAMESPACE,
        selector="app=prometheus",
        step="prometheus",
        required=False,
    ),
    Component(
        name="Traefik",
        namespace=INGRESS_NAMESPACE,
        selector="app.kubernetes.io/name=traefik",
        step="ingress",
        required=False,
    ),
    Component(
        name="cert-manager",
        namespace="cert-manager",
        selector="app.kubernetes.io/instance=cert-manager",
        step="cert-manager",
    ),
    Component(
        name="ClickHouse operator",
        namespace="clickhouse-operator",
        selector="app.kubernetes.io/instance=clickhouse-operator",
        step="clickhouse-operator",
    ),
)

OLLAMA = Service(namespace=MODELS_NAMESPACE, name="ollama", port=11434)
OLLAMA_URL = f"http://{OLLAMA.name}.{OLLAMA.namespace}.svc.cluster.local:{OLLAMA.port}"

# The probes' own model group, added next to the lab config's: it points at a host that doesn't exist,
# and falls back to the default chat model group.
CHAT_BROKEN = "chat-broken"
BROKEN_URL = "http://does-not-exist.models.svc.cluster.local:1234"

# The probe teams, always created with the limits the probes rely on.
PAYMENTS_AI = "payments-ai"
SUPPORT_BOT = "support-bot"
PROBE_TEAMS = (PAYMENTS_AI, SUPPORT_BOT)
MASTER_KEY_ENV = "LITELLM_MASTER_KEY"
# The LiteLLM UI's admin login (UI_USERNAME/UI_PASSWORD), so the master key is never typed into a browser.
GATEWAY_UI_USER = "admin"
GATEWAY_UI_PASSWORD_ENV = "LITELLM_UI_PASSWORD"  # noqa: S105 (a credential's name, not a password)
# The key Prometheus scrapes the gateway with (the prometheus step).
SCRAPE_KEY_ENV = "LITELLM_KEY_PROMETHEUS"
# The basic-auth password the ingress puts in front of Prometheus, which has no login (the ingress step).
PROMETHEUS_PASSWORD_ENV = "PROMETHEUS_PASSWORD"  # noqa: S105 (a credential's name, not a password)
PROMETHEUS_USER = "admin"


def key_var(team: str, member: str | None = None) -> str:
    """The credential holding a key: support-bot → LITELLM_KEY_SUPPORT_BOT, and for member alice of
    search → LITELLM_KEY_SEARCH_ALICE."""
    name = team if member is None else f"{team}_{member}"
    return f"LITELLM_KEY_{name.upper().replace('-', '_')}"


def key_alias(holder: str) -> str:
    """The alias the teams step gives a key: search → search-key, search/alice → search/alice-key."""
    return f"{holder}-key"


def holder_of(alias: str) -> str | None:
    """Who a key alias from `key_alias` names; None for any other alias."""
    return alias.removesuffix("-key") if alias.endswith("-key") else None


class Tool(StrEnum):
    """What `connect` sets up to use the gateway, each with a key of its own per holder: Claude Code, or any tool by
    the API it speaks."""

    claude_code = "claude-code"
    anthropic = "anthropic"  # any tool on Anthropic's Messages API
    openai = "openai"  # any OpenAI-compatible tool
    env = "env"  # both APIs' variables, for scripts


CONNECT = "connect"  # the first part of a tool key's alias


def tool_key_var(holder: str, tool: str) -> str:
    """The credential holding the key `connect` made for a tool: claude-code for search/alice →
    LITELLM_KEY_SEARCH_ALICE_CLAUDE_CODE."""
    team, _, member = holder.partition("/")
    return f"{key_var(team, member or None)}_{tool.upper().replace('-', '_')}"


def tool_key_alias(holder: str, tool: str) -> str:
    """connect/claude-code/search/alice: no other alias starts with connect/."""
    return f"{CONNECT}/{tool}/{holder}"


def tool_key_of(alias: str) -> tuple[str, str] | None:
    """The holder and the tool a `tool_key_alias` names; None for any other alias."""
    prefix, _, rest = alias.partition("/")
    tool, _, holder = rest.partition("/")
    return (holder, tool) if prefix == CONNECT and tool and holder else None


def member_id(team: str, member: str) -> str:
    """The member's user id on the gateway, as `chat --as` spells it: search/alice. A member belongs to one
    team, so the team is part of its identity."""
    return f"{team}/{member}"


def probe_teams(default_chat: str, default_embed: str) -> tuple[Team, Team]:
    """Their models follow the lab config's default model groups. Budgets are generous on purpose: the
    probes that need to run out of budget make throwaway keys, and load/chaos runs spend a few fake dollars."""
    return (
        Team(
            alias=PAYMENTS_AI,
            env_var=key_var(PAYMENTS_AI),
            models=(default_chat, CHAT_BROKEN),
            rpm_limit=3,
            max_budget=1000.0,
            limits_on_key=True,
        ),
        Team(
            alias=SUPPORT_BOT,
            env_var=key_var(SUPPORT_BOT),
            models=(default_chat, default_embed),
            rpm_limit=600,
            max_budget=1000.0,
            limits_on_key=True,
        ),
    )
