"""The platform's credentials: one Secret in the cluster, their only source (docs/adr/0003).

Every machine that drives the platform reads and writes the same Secret over the Kubernetes API, so a second
workstation needs nothing but its kubeconfig. It lives in kube-system, like the lab host's facts: `teardown`
keeps it, so a rebuilt platform gets the same passwords and keys, and `teardown --cluster` deletes it.
"""

import base64
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from llm_bonsai.catalog import PROMETHEUS_PASSWORD_ENV, SCRAPE_KEY_ENV
from llm_bonsai.errors import LabError

NAMESPACE = "kube-system"
SECRET = "llm-bonsai-credentials"  # noqa: S105 (a Secret's name, not a password)
WHERE = f"{NAMESPACE}/{SECRET}"

# The setup step that writes a value, for the ones `setup secrets` and `setup teams` don't.
WRITTEN_BY = {SCRAPE_KEY_ENV: "setup prometheus", PROMETHEUS_PASSWORD_ENV: "setup ingress"}


def secret(
    name: str, namespace: str, data: Mapping[str, str], type_: str = "Opaque", labels: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace, **({"labels": labels} if labels else {})},
        "type": type_,
        "data": encoded(data),
    }


def encoded(data: Mapping[str, str]) -> dict[str, str]:
    return {key: base64.b64encode(value.encode()).decode() for key, value in data.items()}


class Secrets(Protocol):
    """What credentials need from the cluster: `Kube` has both."""

    def secret_data(self, namespace: str, name: str) -> dict[str, str] | None: ...

    def patch_secret(self, namespace: str, name: str, changes: Mapping[str, str | None]) -> None: ...


class Credentials:
    """The platform's credentials, read once per command and written through as they change.

    Each write sends only what changed, so two machines writing at once don't undo each other. Shell
    variables are never read: an exported LANGFUSE_SECRET_KEY for some other Langfuse must not reach the platform.
    """

    def __init__(self, secrets: Secrets) -> None:
        self._secrets = secrets
        self._values: dict[str, str] | None = None

    def all(self) -> dict[str, str]:
        if self._values is None:
            self._values = self._secrets.secret_data(NAMESPACE, SECRET) or {}
        return dict(self._values)

    def find(self, name: str) -> str | None:
        return self.all().get(name) or None

    def get(self, name: str) -> str:
        value = self.find(name)
        if value is None:
            if not name.isupper():
                raise LabError(f"{name} isn't a credential's name; `llm-bonsai credentials show` lists them")
            step = WRITTEN_BY.get(name) or (
                "setup teams"
                if name.startswith("LITELLM_KEY_")
                else f"credentials set {name}"
                if name.endswith("_API_KEY")  # a provider's key, which only you can give
                else "setup secrets"
            )
            raise LabError(f"{name} missing from the platform's credentials ({WHERE}); run `llm-bonsai {step}`")
        return value

    def missing(self, names: Iterable[str]) -> list[str]:
        values = self.all()
        return [name for name in names if not values.get(name)]

    def set(self, name: str, value: str) -> None:
        self.update({name: value})

    def update(self, values: Mapping[str, str]) -> None:
        current = self.all()
        changed = {name: value for name, value in values.items() if current.get(name) != value}
        if changed:  # an unchanged value isn't written again
            self._save(changed)

    def remove(self, name: str) -> None:
        if name in self.all():
            self._save({name: None})

    def fill_missing(self, generators: Mapping[str, Callable[[], str]]) -> list[str]:
        """Generate the values that are missing and return their names; existing ones are kept."""
        added = self.missing(generators)
        self.update({name: generators[name]() for name in added})
        return added

    def add_new(self, values: Mapping[str, str]) -> list[str]:
        """Import a backup: add the values the credentials don't have yet, refusing any that would replace a different
        one; the names added."""
        current = self.all()
        conflicting = sorted(name for name, value in values.items() if current.get(name) not in (None, value))
        if conflicting:
            raise LabError(
                f"the platform's credentials already hold other values for {', '.join(conflicting)}; "
                "nothing was imported. Values its databases started with can't change."
            )
        added = {name: value for name, value in values.items() if name not in current}
        if added:
            self._save(added)
        return sorted(added)

    def _save(self, changes: Mapping[str, str | None]) -> None:
        self._secrets.patch_secret(NAMESPACE, SECRET, changes)
        values = self.all()
        for name, value in changes.items():
            if value is None:
                values.pop(name, None)
            else:
                values[name] = value
        self._values = values
