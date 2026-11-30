"""The lab's .env: its only source of credentials."""

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from dotenv import dotenv_values, set_key, unset_key

from llm_bonsai.catalog import SCRAPE_KEY_ENV
from llm_bonsai.errors import LabError


class EnvFile:
    """The lab's .env, its only source of credentials.

    Shell variables are ignored on purpose: an exported LANGFUSE_SECRET_KEY for some
    other Langfuse must not leak into the lab. The file is read on every call because
    `setup secrets` and `setup teams` write to it while the process runs.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def find(self, name: str) -> str | None:
        return dotenv_values(self.path).get(name) or None

    def get(self, name: str) -> str:
        value = self.find(name)
        if value is None:
            if name == SCRAPE_KEY_ENV:
                step = "setup prometheus"
            else:
                step = "setup teams" if name.startswith("LITELLM_KEY_") else "setup secrets"
            raise LabError(f"{name} missing from {self.path}; run `llm-bonsai {step}`")
        return value

    def set(self, name: str, value: str) -> None:
        self._create()
        set_key(self.path, name, value)

    def remove(self, name: str) -> None:
        if self.find(name) is not None:
            unset_key(self.path, name)

    def missing(self, names: Iterable[str]) -> list[str]:
        existing = dotenv_values(self.path) if self.path.exists() else {}
        return [name for name in names if not existing.get(name)]

    def fill_missing(self, generators: Mapping[str, Callable[[], str]]) -> list[str]:
        """Generate the values that are missing and return their names; existing ones are kept."""
        added = self.missing(generators)
        self._create()
        for name in added:
            set_key(self.path, name, generators[name]())
        return added

    def _create(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600)
        self.path.chmod(0o600)  # touch's mode applies only to a new file; this one holds passwords
