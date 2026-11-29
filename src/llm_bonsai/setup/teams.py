"""The teams on the gateway: the probe teams, then the lab config's, each with a long-lived team key and
a key per member, all saved to .env.

Safe to re-run: teams are matched by alias and members by user id, and a key already in .env is kept
as long as the gateway still recognises it, with its models and limits updated to match. Teams and
members the gateway has beyond these are reported, and deleted with `prune`.
"""

from collections.abc import Sequence
from typing import Any

from llm_bonsai import report
from llm_bonsai.catalog import key_var, member_id, probe_teams
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.config import EnvFile
from llm_bonsai.lab_config import LabConfig, limits
from llm_bonsai.models import GatewayTeam, Member, Team


def planned(config: LabConfig) -> tuple[Team, ...]:
    """Every team the gateway should have, as it should have it."""
    configured = tuple(
        Team(
            alias=team.alias,
            env_var=key_var(team.alias),
            models=team.models,
            rpm_limit=team.rpm_limit,
            max_budget=team.max_budget,
            members=tuple(
                Member(
                    user_id=member_id(team.alias, member.name),
                    env_var=key_var(team.alias, member.name),
                    models=member.models or team.models,
                    rpm_limit=member.rpm_limit,
                    max_budget=member.max_budget,
                )
                for member in team.members
            ),
        )
        for team in config.teams
    )
    return (*probe_teams(config.default_chat, config.default_embed), *configured)


def ensure_teams(admin: GatewayAdmin, env: EnvFile, teams: Sequence[Team], prune: bool = False) -> None:
    for team in teams:
        found = admin.ensure_team(team.alias, list(team.models), **team.team_limits())
        saved = ensure_key(admin, env, team.env_var, f"{team.alias}-key", found.team_id, None, team.key_limits())
        shared = "" if team.limits_on_key or not team.members else " for the whole team"
        report.line(
            (team.alias, "bold"),
            f": team {found.team_id}, {saved} "
            f"(models {', '.join(team.models)}; {limits(team.rpm_limit, team.max_budget)}{shared})",
        )
        for member in team.members:
            if member.user_id not in found.member_ids:
                admin.add_member(found.team_id, member.user_id)
            key_alias = f"{member.user_id}-key"
            saved = ensure_key(
                admin, env, member.env_var, key_alias, found.team_id, member.user_id, member.key_limits()
            )
            own = limits(member.rpm_limit, member.max_budget).replace("no limits", "the team's limits")
            report.line(
                ("  " + member.user_id, "bold"), f": member, {saved} (models {', '.join(member.models)}; {own})"
            )
    clean_up(admin, env, teams, prune)


def ensure_key(
    admin: GatewayAdmin,
    env: EnvFile,
    env_var: str,
    alias: str,
    team_id: str,
    user_id: str | None,
    key_limits: dict[str, Any],
) -> str:
    """The key in .env, kept while the gateway still recognises it, or a new one saved there."""
    key = env.find(env_var)
    if key and admin.key_is_valid(key):
        # A changed limit or model list takes effect on re-run.
        admin.update_key(key, **key_limits)
        return "existing key updated"
    # A key left over from a lost .env would block the alias; remove it first.
    admin.delete_key_alias(alias)
    env.set(env_var, admin.generate_key(team_id, alias, user_id, **key_limits))
    return f"new key saved as {env_var}"


def created_member(team: GatewayTeam, user_id: str) -> tuple[str, str] | None:
    """(team alias, member name) for a member `setup teams` added, whose user exists for this team only;
    None for one added some other way, such as in the LiteLLM UI."""
    if team.team_alias is None or not user_id.startswith(f"{team.team_alias}/"):
        return None
    return team.team_alias, user_id.removeprefix(f"{team.team_alias}/")


def clean_up(admin: GatewayAdmin, env: EnvFile, teams: Sequence[Team], prune: bool) -> None:
    """Report the teams and members the gateway has beyond `teams`, or with `prune`, delete them, their
    keys, and the users and .env entries `setup teams` made for them."""
    wanted = {team.alias: {member.user_id for member in team.members} for team in teams}
    extra_teams: list[GatewayTeam] = []
    extra_members: list[tuple[GatewayTeam, str]] = []
    for team in admin.teams():
        if team.team_alias not in wanted:
            extra_teams.append(team)
        else:
            extra_members += [(team, user_id) for user_id in sorted(team.member_ids - wanted[team.team_alias])]
    if not extra_teams and not extra_members:
        return
    described = [f"team {team.team_alias or team.team_id}" for team in extra_teams]
    described += [f"member {user_id}" for _, user_id in extra_members]
    if not prune:
        report.line(
            ("not in the lab config: ", "bold yellow"),
            f"{', '.join(described)}. `llm-bonsai setup teams --prune` deletes them and their keys.",
        )
        return
    for team in extra_teams:
        admin.delete_team(team.team_id)  # and its keys
        if team.team_alias is not None:
            env.remove(key_var(team.team_alias))
        for user_id in team.member_ids:
            forget_member(admin, env, team, user_id)
    for team, user_id in extra_members:
        admin.remove_member(team.team_id, user_id)  # and its keys in the team
        forget_member(admin, env, team, user_id)
    report.line(("deleted ", "bold"), f"{', '.join(described)}, with their keys")


def forget_member(admin: GatewayAdmin, env: EnvFile, team: GatewayTeam, user_id: str) -> None:
    created = created_member(team, user_id)
    if created is not None:
        admin.delete_user(user_id)
        env.remove(key_var(*created))
