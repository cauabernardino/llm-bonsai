"""The fixed parts of the lab: namespaces, Services, the probes' model group and teams. What the user
configures is in lab_config."""

from llm_bonsai.models import Service, Team

# Also spelled out in infra/ (namespaces.yaml, the plain manifests, Service hosts in the values files).
GATEWAY_NAMESPACE = "gateway"  # LiteLLM and the state only it uses: Postgres, Valkey
MODELS_NAMESPACE = "models"  # model servers: Ollama
OBSERVABILITY_NAMESPACE = "observability"  # Langfuse and Prometheus
LAB_NAMESPACES = (GATEWAY_NAMESPACE, MODELS_NAMESPACE, OBSERVABILITY_NAMESPACE)

GATEWAY = Service(namespace=GATEWAY_NAMESPACE, name="litellm", port=4000)
LANGFUSE = Service(namespace=OBSERVABILITY_NAMESPACE, name="langfuse-web", port=3000)
# Optional (`llm-bonsai setup prometheus`): not part of `setup all`.
PROMETHEUS = Service(namespace=OBSERVABILITY_NAMESPACE, name="prometheus", port=9090)
# The project Langfuse's headless init creates.
LANGFUSE_PROJECT_ID = "llm-bonsai"
GATEWAY_POD_LABELS = "app.kubernetes.io/name=litellm,app.kubernetes.io/component=proxy"

OLLAMA_URL = "http://ollama.models.svc.cluster.local:11434"

# The probes' own model group, added next to the lab config's: it points at a host that doesn't exist,
# and falls back to the default chat model group.
CHAT_BROKEN = "chat-broken"
BROKEN_URL = "http://does-not-exist.models.svc.cluster.local:1234"

# The probe teams, always created with the limits the probes rely on.
PAYMENTS_AI = "payments-ai"
SUPPORT_BOT = "support-bot"


def key_var(alias: str) -> str:
    """The .env variable holding a team's key: support-bot → LITELLM_KEY_SUPPORT_BOT."""
    return f"LITELLM_KEY_{alias.upper().replace('-', '_')}"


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
        ),
        Team(
            alias=SUPPORT_BOT,
            env_var=key_var(SUPPORT_BOT),
            models=(default_chat, default_embed),
            rpm_limit=600,
            max_budget=1000.0,
        ),
    )
