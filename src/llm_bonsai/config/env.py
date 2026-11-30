"""The lab's .env: its only source of credentials."""

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from dotenv import dotenv_values, set_key, unset_key

from llm_bonsai.catalog import PROMETHEUS_PASSWORD_ENV, SCRAPE_KEY_ENV
from llm_bonsai.errors import LabError

# The setup step that writes a value, for the ones `setup secrets` and `setup teams` don't.
WRITTEN_BY = {SCRAPE_KEY_ENV: "setup prometheus", PROMETHEUS_PASSWORD_ENV: "setup ingress"}


class EnvFile:
    """The lab's .env, its only source of credentials.

    Shell variables are ignored on purpose: an exported LANGFUSE_SECRET_KEY for some
    other Langfuse must not leak into the lab. The file is read on every call because
    `setup secrets` and `setup teams` write to it while the process runs.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.changed: list[str] = []  # what this process wrote or removed, in order

    def _changed(self, *names: str) -> None:
        self.changed += [name for name in names if name not in self.changed]

    def find(self, name: str) -> str | None:
        return dotenv_values(self.path).get(name) or None

    def get(self, name: str) -> str:
        value = self.find(name)
        if value is None:
            step = WRITTEN_BY.get(name) or ("setup teams" if name.startswith("LITELLM_KEY_") else "setup secrets")
            raise LabError(f"{name} missing from {self.path}; run `llm-bonsai {step}`")
        return value

    def set(self, name: str, value: str) -> None:
        self._create()
        set_key(self.path, name, value)
        self._changed(name)

    def remove(self, name: str) -> None:
        if self.find(name) is not None:
            unset_key(self.path, name)
            self._changed(name)

    def missing(self, names: Iterable[str]) -> list[str]:
        existing = dotenv_values(self.path) if self.path.exists() else {}
        return [name for name in names if not existing.get(name)]

    def fill_missing(self, generators: Mapping[str, Callable[[], str]]) -> list[str]:
        """Generate the values that are missing and return their names; existing ones are kept."""
        added = self.missing(generators)
        self._create()
        for name in added:
            set_key(self.path, name, generators[name]())
        self._changed(*added)
        return added

    def _create(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600)
        self.path.chmod(0o600)  # touch's mode applies only to a new file; this one holds passwords
