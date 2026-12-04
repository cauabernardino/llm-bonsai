"""The teams on the gateway: the probe teams, then the lab config's, each with a long-lived team key and
a key per member, all saved to the platform's credentials.

Safe to re-run: teams are matched by alias and members by user id, and a key already in the credentials is kept
as long as the gateway still recognises it, with its models and limits updated to match. Teams and
members the gateway has beyond these are reported, and deleted with `prune`.
"""

from collections.abc import Callable, Sequence
from typing import Any

from llm_bonsai import report
from llm_bonsai.catalog import (
    SCRAPE_KEY_ENV,
    SUPPORT_BOT,
    Tool,
    key_alias,
    key_var,
    member_id,
    probe_teams,
    tool_key_alias,
    tool_key_var,
)
from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.config.lab_config import TEAM_NAME, LabConfig, limits
from llm_bonsai.errors import LabError
from llm_bonsai.models.gateway import GatewayTeam
from llm_bonsai.models.lab import Member, Team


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
                    models=team.models if member.models is None else member.models,
                    rpm_limit=member.rpm_limit,
                    max_budget=member.max_budget,
                )
                for member in team.members
            ),
        )
        for team in config.teams
    )
    return (*probe_teams(config.default_chat, config.default_embed), *configured)


def default_as(config: LabConfig) -> str:
    """Whose key `chat` and `eval run` use without --as: the lab config's first member (the one `config init`
    made for whoever ran it), else its first team, else the probe team support-bot."""
    for team in config.teams:
        if team.members:
            return f"{team.alias}/{team.members[0].name}"
    return config.teams[0].alias if config.teams else SUPPORT_BOT


def without_budget(config: LabConfig) -> list[str]:
    """The lab config's teams that may use a provider's model group with no max_budget: their team key's
    spend has no cap, whatever their members' budgets."""
    paid = {group.name for group in config.models if not group.local}
    return [team.alias for team in config.teams if team.max_budget is None and paid & set(team.models)]


def warn_without_budget(config: LabConfig) -> None:
    unbudgeted = without_budget(config)
    if unbudgeted:
        report.note(
            f"{', '.join(unbudgeted)} may use a provider's model group with no max_budget: nothing caps what its "
            "team key spends of your money. Give each team that reaches one a max_budget."
        )


def ensure_teams(
    admin: GatewayAdmin,
    credentials: Credentials,
    teams: Sequence[Team],
    prune: bool = False,
    confirm: Callable[[str], None] = lambda what: None,
) -> bool:
    """`confirm` is called with what `prune` would delete, before it does, and raises to stop it. Whether the
    gateway now has exactly `teams`: without `prune`, teams and members beyond them stay."""
    for team in teams:
        found = admin.ensure_team(team.alias, list(team.models), **team.team_limits())
        saved = ensure_holder_key(admin, credentials, team.env_var, found.team_id, team.alias, None, team.key_limits())
        refresh_tool_keys(admin, credentials, team.alias, team.key_limits())
        shared = "" if team.limits_on_key or not team.members else " for the whole team"
        report.line(
            (team.alias, "bold"),
            f": team {found.team_id}, {saved} "
            f"(models {', '.join(team.models)}; {limits(team.rpm_limit, team.max_budget)}{shared})",
        )
        for member in team.members:
            if member.user_id not in found.member_ids:
                admin.add_member(found.team_id, member.user_id)
            saved = ensure_holder_key(
                admin, credentials, member.env_var, found.team_id, member.user_id, member.user_id, member.key_limits()
            )
            refresh_tool_keys(admin, credentials, member.user_id, member.key_limits())
            own = limits(member.rpm_limit, member.max_budget, none="the team's limits")
            report.line(
                ("  " + member.user_id, "bold"), f": member, {saved} (models {', '.join(member.models)}; {own})"
            )
    return clean_up(admin, credentials, teams, prune, confirm)


def ensure_key(
    admin: GatewayAdmin,
    credentials: Credentials,
    env_var: str,
    alias: str,
    key_limits: dict[str, Any],
    generate: Callable[[], str],
) -> tuple[str, bool]:
    """The key in the credentials, kept while the gateway still recognises it (with `key_limits` applied, so a changed
    limit takes effect on re-run), or a new one from `generate`, saved there. And whether it is new."""
    key = credentials.find(env_var)
    if key and admin.key_is_valid(key, alias):
        admin.update_key(key, **key_limits)
        return key, False
    # A key left over from lost credentials would block the alias; remove it first.
    admin.delete_key_alias(alias)
    key = generate()
    credentials.set(env_var, key)
    return key, True


def refresh_tool_keys(admin: GatewayAdmin, credentials: Credentials, holder: str, key_limits: dict[str, Any]) -> None:
    """Give the keys `connect` made for the holder's tools the holder's models and limits, as the lab config now
    has them: a model or budget taken away from the holder is taken from its tools too."""
    for tool in Tool:
        key = credentials.find(tool_key_var(holder, tool))
        if key and admin.key_is_valid(key, tool_key_alias(holder, tool)):
            admin.update_key(key, **key_limits)


def ensure_holder_key(
    admin: GatewayAdmin,
    credentials: Credentials,
    env_var: str,
    team_id: str,
    holder: str,
    user_id: str | None,
    key_limits: dict[str, Any],
) -> str:
    """A team's or member's key; what happened to it, as `setup teams` reports it."""
    alias = key_alias(holder)
    _, new = ensure_key(
        admin,
        credentials,
        env_var,
        alias,
        key_limits,
        lambda: admin.generate_key(team_id, alias, user_id, **key_limits),
    )
    return f"new key saved as {env_var}" if new else "existing key updated"


def clean_up(
    admin: GatewayAdmin, credentials: Credentials, teams: Sequence[Team], prune: bool, confirm: Callable[[str], None]
) -> bool:
    """Report the teams and members the gateway has beyond `teams`, or with `prune`, delete them, their
    keys, and the users and credentials `setup teams` made for them. Whether none are left."""
    wanted = {team.alias: {member.user_id for member in team.members} for team in teams}
    extra_teams: list[GatewayTeam] = []
    extra_members: list[tuple[GatewayTeam, str]] = []
    for team in admin.teams():
        if team.team_alias not in wanted:
            extra_teams.append(team)
        else:
            extra_members += [(team, user_id) for user_id in sorted(team.member_ids - wanted[team.team_alias])]
    if not extra_teams and not extra_members:
        return True
    described = ", ".join(
        [f"team {team.team_alias or team.team_id}" for team in extra_teams]
        + [f"member {user_id}" for _, user_id in extra_members]
    )
    if not prune:
        report.line(
            ("not in the lab config: ", "bold yellow"),
            f"{described}. `llm-bonsai setup teams --prune` deletes them and their keys.",
        )
        return False
    confirm(described)
    # Keys still in use: a UI-made team or user whose name maps onto one of them mustn't clear it.
    holders = [team.alias for team in teams] + [member.user_id for team in teams for member in team.members]
    kept = {SCRAPE_KEY_ENV} | {held for holder in holders for held in holder_vars(holder)}
    for team, user_id in extra_members:
        admin.remove_member(team.team_id, user_id)  # and its keys in the team
        forget_member(admin, credentials, team, user_id, kept)
    for team in extra_teams:
        # Members first: once the team is gone, nothing would lead a re-run back to their users.
        for user_id in sorted(team.member_ids):
            forget_member(admin, credentials, team, user_id, kept)
        admin.delete_team(team.team_id)  # and its keys
        if team.team_alias is not None and TEAM_NAME.fullmatch(team.team_alias):
            forget_keys(credentials, team.team_alias, kept)
    report.line(("deleted ", "bold"), f"{described}, with their keys")
    return True


def forget_member(
    admin: GatewayAdmin, credentials: Credentials, team: GatewayTeam, user_id: str, kept: set[str]
) -> None:
    """Delete the user and credential of a member `setup teams` added: one named <alias>/<name>, which
    exists for that team only. One added some other way, such as in the LiteLLM UI, keeps its user."""
    alias, _, name = user_id.partition("/")
    if alias != team.team_alias or not TEAM_NAME.fullmatch(alias) or not TEAM_NAME.fullmatch(name):
        return
    admin.delete_user(user_id)
    forget_keys(credentials, user_id, kept)


def holder_vars(holder: str) -> list[str]:
    """The credentials of a team's or member's keys: its own, and the ones `connect` made for its tools."""
    team, _, member = holder.partition("/")
    return [key_var(team, member or None), *(tool_key_var(holder, tool) for tool in Tool)]


def forget_keys(credentials: Credentials, holder: str, kept: set[str]) -> None:
    for name in holder_vars(holder):
        if name not in kept:
            credentials.remove(name)


def key_holder(teams: Sequence[Team], name: str) -> Team | Member:
    """The team or member a name picks: a team alias, or team/member."""
    alias, slash, member = name.partition("/")
    team = next((team for team in teams if team.alias == alias), None)
    if team is None:
        raise LabError(f"no team {alias!r}; the platform has {', '.join(team.alias for team in teams)}")
    if not slash:
        return team
    found = next((m for m in team.members if m.user_id == name), None)
    if found is None:
        members = ", ".join(m.user_id for m in team.members) or "none"
        raise LabError(f"team {alias} has no member {member!r} in the lab config (its members: {members})")
    return found
