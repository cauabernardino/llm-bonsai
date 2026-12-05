"""Teams and keys as the gateway's management API returns them."""

from typing import Annotated

from llm_bonsai.models.base import ApiRecord, null_as

# The user the gateway's master key acts as.
MASTER_KEY_USER = "default_user_id"


class TeamMembership(ApiRecord):
    user_id: str | None = None


class GatewayTeam(ApiRecord):
    """A team as /team/list returns it. Teams made in the LiteLLM UI may have no alias."""

    team_id: str
    team_alias: str | None = None
    members_with_roles: Annotated[tuple[TeamMembership, ...], null_as(())] = ()

    @property
    def member_ids(self) -> set[str]:
        """Its members' user ids, admins included; not the master key's user, which the gateway adds to
        every team it creates."""
        return {m.user_id for m in self.members_with_roles if m.user_id and m.user_id != MASTER_KEY_USER}


class KeyInfo(ApiRecord):
    key_alias: str | None = None
    spend: Annotated[float, null_as(0.0)] = 0.0
    blocked: Annotated[bool, null_as(False)] = False


class Endpoint(ApiRecord):
    error: str | None = None


class HealthReport(ApiRecord):
    """What /health?model=… found when it sent the group's deployments a request each."""

    healthy_count: Annotated[int, null_as(0)] = 0
    unhealthy_endpoints: Annotated[tuple[Endpoint, ...], null_as(())] = ()
