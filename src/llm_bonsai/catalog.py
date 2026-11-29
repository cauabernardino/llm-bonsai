"""What the lab consists of, as declared under infra/: namespaces, Services, model groups and teams."""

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

# Model groups from infra/litellm/values.yaml. chat-broken points at a host that doesn't exist.
CHAT_SMALL = "chat-small"
CHAT_BROKEN = "chat-broken"
EMBED = "embed"

# Budgets are generous on purpose: the probes that need to run out of budget create
# their own throwaway keys, and load/chaos runs spend a few fake dollars each.
PAYMENTS_AI = Team(
    alias="payments-ai",
    env_var="LITELLM_KEY_PAYMENTS_AI",
    models=(CHAT_SMALL, CHAT_BROKEN),
    rpm_limit=3,
    max_budget=1000.0,
)
SUPPORT_BOT = Team(
    alias="support-bot",
    env_var="LITELLM_KEY_SUPPORT_BOT",
    models=(CHAT_SMALL, EMBED),
    rpm_limit=600,
    max_budget=1000.0,
)
TEAMS = [PAYMENTS_AI, SUPPORT_BOT]
