"""Dev-only secrets: random values in the platform's credentials, mirrored into each component's Secrets."""

import hashlib
import json
import secrets
from collections.abc import Callable
from typing import Any

from llm_bonsai.catalog import (
    GATEWAY_NAMESPACE,
    GATEWAY_UI_PASSWORD_ENV,
    GATEWAY_UI_USER,
    MASTER_KEY_ENV,
    OBSERVABILITY_NAMESPACE,
)
from llm_bonsai.clients.credentials import Credentials, secret
from llm_bonsai.config.lab_config import LabConfig


def password() -> str:
    return secrets.token_urlsafe(24)


GENERATORS: dict[str, Callable[[], str]] = {
    # LiteLLM requires the master key to start with "sk-".
    MASTER_KEY_ENV: lambda: f"sk-{password()}",
    GATEWAY_UI_PASSWORD_ENV: password,
    "LITELLM_DB_PASSWORD": password,
    "LANGFUSE_SALT": password,
    "LANGFUSE_ENCRYPTION_KEY": lambda: secrets.token_hex(32),  # must be 64 hex chars
    "LANGFUSE_NEXTAUTH_SECRET": password,
    "LANGFUSE_DB_PASSWORD": password,
    "LANGFUSE_CLICKHOUSE_PASSWORD": password,
    "LANGFUSE_REDIS_PASSWORD": password,
    "LANGFUSE_S3_PASSWORD": password,
    # Project API keys, created by Langfuse's headless init. These names are also what
    # the Langfuse SDK and LiteLLM's langfuse_otel callback read.
    "LANGFUSE_PUBLIC_KEY": lambda: f"pk-lf-{secrets.token_hex(16)}",
    "LANGFUSE_SECRET_KEY": lambda: f"sk-lf-{secrets.token_hex(16)}",
    "LANGFUSE_INIT_USER_EMAIL": lambda: "admin@example.com",
    "LANGFUSE_INIT_USER_PASSWORD": password,
}


UI_SECRET = "litellm-ui"  # noqa: S105 (a Secret's name, not a password)
PROVIDERS_SECRET = "litellm-providers"  # noqa: S105 (written by the litellm step, from the lab config)

# Generated values no database keeps, so the secrets step adds them to a platform whose databases already
# started: a platform made before they existed gets them on its next run.
ADDABLE_LATER = frozenset({GATEWAY_UI_PASSWORD_ENV})

# The Secrets holding passwords that Postgres and ClickHouse keep from their first start:
# replacing them breaks the platform until its volumes are wiped.
PERSISTED_SECRETS = (("litellm-db", GATEWAY_NAMESPACE), ("langfuse", OBSERVABILITY_NAMESPACE))


def provider_keys(credentials: Credentials, config: LabConfig) -> dict[str, Any]:
    """The keys of the providers the lab config's model groups use, for the gateway's environment."""
    names = sorted({group.key for group in config.models if group.key})
    return secret(PROVIDERS_SECRET, GATEWAY_NAMESPACE, {name: credentials.get(name) for name in names})


def checksum(data: dict[str, str]) -> str:
    """A short fingerprint of a Secret's data, which changes when any value does."""
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def kubernetes_secrets(credentials: Credentials) -> list[dict[str, Any]]:
    """Each component's Secrets, built from the platform's credentials alone (never from shell variables)."""
    db_password = credentials.get("LANGFUSE_DB_PASSWORD")
    redis_password = credentials.get("LANGFUSE_REDIS_PASSWORD")
    s3_password = credentials.get("LANGFUSE_S3_PASSWORD")
    # SeaweedFS reads its S3 identities from this JSON; Langfuse signs requests with the same pair.
    seaweedfs_identities = {
        "identities": [
            {
                "name": "langfuse",
                "credentials": [{"accessKey": "langfuse", "secretKey": s3_password}],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            }
        ]
    }
    return [
        secret("litellm-master-key", GATEWAY_NAMESPACE, {"master-key": credentials.get(MASTER_KEY_ENV)}),
        # The gateway reads both as environment variables (envSecrets in infra/litellm/values.yaml).
        secret(
            UI_SECRET,
            GATEWAY_NAMESPACE,
            {"UI_USERNAME": GATEWAY_UI_USER, "UI_PASSWORD": credentials.get(GATEWAY_UI_PASSWORD_ENV)},
        ),
        secret(
            "litellm-db", GATEWAY_NAMESPACE, {"username": "litellm", "password": credentials.get("LITELLM_DB_PASSWORD")}
        ),
        secret(
            "litellm-langfuse",
            GATEWAY_NAMESPACE,
            {
                "LANGFUSE_PUBLIC_KEY": credentials.get("LANGFUSE_PUBLIC_KEY"),
                "LANGFUSE_SECRET_KEY": credentials.get("LANGFUSE_SECRET_KEY"),
            },
        ),
        # One Secret for the whole Langfuse chart: its subcharts each read their own keys.
        secret(
            "langfuse",
            OBSERVABILITY_NAMESPACE,
            {
                "salt": credentials.get("LANGFUSE_SALT"),
                "encryption-key": credentials.get("LANGFUSE_ENCRYPTION_KEY"),
                "nextauth-secret": credentials.get("LANGFUSE_NEXTAUTH_SECRET"),
                "postgresql-password": db_password,
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD": db_password,
                "POSTGRES_DB": "langfuse",
                "USERDB_USER": "langfuse",
                "USERDB_PASSWORD": db_password,
                "clickhouse-password": credentials.get("LANGFUSE_CLICKHOUSE_PASSWORD"),
                "redis-password": redis_password,
                "default": redis_password,
                "s3-user": "langfuse",
                "s3-password": s3_password,
                "seaweedfs_s3_config": json.dumps(seaweedfs_identities),
                "init-public-key": credentials.get("LANGFUSE_PUBLIC_KEY"),
                "init-secret-key": credentials.get("LANGFUSE_SECRET_KEY"),
                "init-user-email": credentials.get("LANGFUSE_INIT_USER_EMAIL"),
                "init-user-password": credentials.get("LANGFUSE_INIT_USER_PASSWORD"),
            },
        ),
    ]
