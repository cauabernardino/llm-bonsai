"""Fakes shared by several test modules."""

from collections.abc import Mapping

from llm_bonsai.clients.credentials import Credentials


class FakeSecrets:
    """The cluster's Secrets, as `Credentials` reads and writes them: decoded, like `Kube` returns them."""

    def __init__(self, **secrets: dict[str, str]) -> None:
        self.secrets = secrets  # name → data
        self.writes = 0

    def secret_data(self, namespace: str, name: str) -> dict[str, str] | None:
        found = self.secrets.get(name)
        return dict(found) if found is not None else None

    def patch_secret(self, namespace: str, name: str, changes: Mapping[str, str | None]) -> None:
        data = self.secrets.setdefault(name, {})
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        self.writes += 1


def credentials(**values: str) -> Credentials:
    """Credentials holding `values`, in a cluster of their own."""
    return Credentials(FakeSecrets(**({"llm-bonsai-credentials": values} if values else {})))
