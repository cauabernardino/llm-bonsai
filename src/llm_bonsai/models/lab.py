"""What the platform is made of: Services, Helm releases, the components `status` reports on, and teams."""

import re
from typing import Any

from llm_bonsai.models.base import Record


class Service(Record):
    namespace: str
    name: str
    port: int


class Chart(Record):
    """A pinned Helm release. `values` is relative to infra/."""

    release: str
    chart: str
    version: str
    namespace: str
    repo: str | None = None
    values: str | None = None
    create_namespace: bool = False
    wait_timeout: str | None = None  # helm --wait --timeout; None = don't wait


class Member(Record):
    """A team member as the gateway knows it: a user in the team, with a key of its own saved to the platform's
    credentials as `env_var`. Its limits apply to its key, within the team's."""

    user_id: str
    env_var: str
    models: tuple[str, ...]
    rpm_limit: int | None = None
    max_budget: float | None = None

    def key_limits(self) -> dict[str, Any]:
        # None too: it clears a limit the key had.
        return {"models": list(self.models), "rpm_limit": self.rpm_limit, "max_budget": self.max_budget}


class Component(Record):
    """A piece of the platform `status` reports on: the pods in `namespace` matching `selector`."""

    name: str
    namespace: str
    selector: str  # equality only, such as app=web,tier=front
    step: str  # the `apply` step that installs it, or "cluster": `host up`
    required: bool = True

    @property
    def slug(self) -> str:
        """How `logs` names it: Langfuse web → langfuse-web, SeaweedFS (S3) → seaweedfs-s3."""
        return re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")


class Team(Record):
    """A gateway team with one long-lived team key, saved to the platform's credentials as `env_var`, and its members.

    A team's limits are the team's own, shared by all its keys. A probe team keeps them on its team key
    instead (`limits_on_key`), so the throwaway keys the probes make under it aren't held to them.
    """

    alias: str
    env_var: str
    models: tuple[str, ...]
    rpm_limit: int | None = None
    max_budget: float | None = None
    members: tuple[Member, ...] = ()
    limits_on_key: bool = False

    def team_limits(self) -> dict[str, Any]:
        """For the team's own record; None clears a limit."""
        limits = {"rpm_limit": self.rpm_limit, "max_budget": self.max_budget}
        return dict.fromkeys(limits) if self.limits_on_key else limits

    def key_limits(self) -> dict[str, Any]:
        limits = {"rpm_limit": self.rpm_limit, "max_budget": self.max_budget}
        return {"models": list(self.models), **(limits if self.limits_on_key else dict.fromkeys(limits))}
