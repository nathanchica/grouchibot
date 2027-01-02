from dataclasses import dataclass

import discord
from discord.ext import commands

from domain.fame.constants import FameAction
from domain.fame.errors import FameError
from domain.fame.parser import (
    extract_fame_check_target_id,
    extract_leading_fame_targets,
    require_fame_action,
)
from utils.user import is_bot_or_system_user, resolve_guild_member_by_id


@dataclass(frozen=True, slots=True)
class FameMentionParseResult:
    """Validated targets and party self-inclusion flag for a fame mention command."""

    targets: tuple[discord.Member, ...] = ()
    all_targets: tuple[discord.Member, ...] = ()
    include_actor: bool = False
    error: FameError | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing succeeded and at least one initial target was resolved."""
        return self.error is None and bool(self.targets)


@dataclass(frozen=True, slots=True)
class FameCheckParseResult:
    """Validated target member for a `@bot fame check @user` mention command."""

    target: discord.Member | None = None
    error: FameError | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing succeeded and a target member was resolved."""
        return self.error is None and self.target is not None


async def parse_fame_mention_args(
    *,
    context: commands.Context,
    args: str | None,
    action: FameAction = "raise",
) -> FameMentionParseResult:
    """Parses and validates leading target user mentions for `@bot fame` / `@bot defame`."""
    require_fame_action(action=action)

    guild = getattr(context, "guild", None)
    if guild is None:
        return FameMentionParseResult(error=FameError.guild_only())

    actor = getattr(context, "author", None)
    if actor is None:
        raise ValueError("context.author is required")

    try:
        target_ids = extract_leading_fame_targets(args=args, action=action)
    except FameError as err:
        return FameMentionParseResult(error=err)

    actor_id = actor.id
    if action == "drop" and actor_id in target_ids:
        return FameMentionParseResult(error=FameError.self_fame(action=action))
    if action == "raise" and len(target_ids) == 1 and target_ids[0] == actor_id:
        return FameMentionParseResult(error=FameError.self_fame(action=action))

    resolved_members: list[discord.Member] = []
    for user_id in target_ids:
        member = await resolve_guild_member_by_id(context=context, user_id=user_id)
        if member is None:
            return FameMentionParseResult(error=FameError.member_not_found(user_id=user_id))
        if is_bot_or_system_user(member):
            is_system = getattr(member, "system", False) is True and getattr(member, "bot", False) is not True
            return FameMentionParseResult(error=FameError.bot_target(action=action, is_system=is_system))
        resolved_members.append(member)

    initial_targets = tuple(member for member in resolved_members if member.id != actor_id)
    if not initial_targets:
        return FameMentionParseResult(error=FameError.self_fame(action=action))

    include_actor = action == "raise" and any(member.id == actor_id for member in resolved_members)

    return FameMentionParseResult(
        targets=initial_targets,
        all_targets=tuple(resolved_members),
        include_actor=include_actor,
    )


async def parse_fame_check_args(
    *,
    context: commands.Context,
    args: str | None,
) -> FameCheckParseResult:
    """Parses and resolves a single `@user` target for `@bot fame check @user`."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return FameCheckParseResult(error=FameError.guild_only())

    try:
        target_id = extract_fame_check_target_id(args=args)
    except FameError as err:
        return FameCheckParseResult(error=err)

    member = await resolve_guild_member_by_id(context=context, user_id=target_id)
    if member is None:
        return FameCheckParseResult(error=FameError.member_not_found(user_id=target_id))

    return FameCheckParseResult(target=member)
