"""The key Prometheus scrapes the gateway with.

/metrics only accepts admin keys. Instead of handing Prometheus the master key, it gets a
key of its own: owned by a read-only admin (`proxy_admin_viewer`) and limited to the
metrics routes, so it can't call models, spend budget or read the management API.
"""

from llm_bonsai import report
from llm_bonsai.catalog import SCRAPE_KEY_ENV
from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.core.teams import ensure_key

SCRAPE_USER = "prometheus"
SCRAPE_KEY_ALIAS = "prometheus-scrape"
# Both spellings: the gateway redirects /metrics to /metrics/.
SCRAPE_LIMITS = {"allowed_routes": ["/metrics", "/metrics/"]}


def ensure_scrape_key(admin: GatewayAdmin, credentials: Credentials) -> str:
    """The scrape key from the credentials if the gateway still knows it, otherwise a new one saved there."""

    def generate() -> str:
        admin.ensure_user(SCRAPE_USER, role="proxy_admin_viewer")
        return admin.generate_user_key(SCRAPE_USER, SCRAPE_KEY_ALIAS, **SCRAPE_LIMITS)

    key, new = ensure_key(admin, credentials, SCRAPE_KEY_ENV, SCRAPE_KEY_ALIAS, SCRAPE_LIMITS, generate)
    if new:
        said = f"new key for read-only admin {SCRAPE_USER!r}, limited to /metrics, saved to the platform's credentials"
    else:
        said = f"existing key kept, limited to {', '.join(SCRAPE_LIMITS['allowed_routes'])}"
    report.line((SCRAPE_KEY_ENV, "bold"), f": {said}")
    return key
