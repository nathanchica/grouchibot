from dataclasses import dataclass

import discord
from discord.ext import commands

from domain.user_characters.errors import UserCharactersError
from domain.user_characters.parser import ParsedUserCharactersSyntax, UserCharactersMentionAction
from utils.user import is_bot_or_system_user, resolve_guild_member_by_id


@dataclass(frozen=True, slots=True)
class ParsedUserCharactersMentionCommand:
    """Validated and target-resolved `@grouchibot characters ...` command payload."""

    action: UserCharactersMentionAction
    character_name: str | None = None
    target_member: discord.Member | None = None

    @property
    def is_admin_action(self) -> bool:
        """Returns True when the resolved command targets another user as an admin action."""
        return self.action in {"admin_add", "admin_remove"}


async def resolve_user_characters_mention_command(
    *,
    context: commands.Context,
    syntax: ParsedUserCharactersSyntax,
) -> ParsedUserCharactersMentionCommand:
    """Resolves guild target members for a syntactically parsed `@grouchibot characters ...` command."""
    if getattr(context, "guild", None) is None:
        raise UserCharactersError.guild_only()

    author = getattr(context, "author", None)
    if author is None:
        raise ValueError("context.author is required")

    if syntax.is_admin_action and syntax.target_user_id is not None:
        if syntax.target_user_id == author.id:
            self_action: UserCharactersMentionAction = "add" if syntax.action == "admin_add" else "remove"
            return ParsedUserCharactersMentionCommand(
                action=self_action,
                character_name=syntax.character_name,
            )
        member = await resolve_guild_member_by_id(context=context, user_id=syntax.target_user_id)
        if member is None:
            raise UserCharactersError.member_not_found(user_id=syntax.target_user_id, action=syntax.action)
        if is_bot_or_system_user(member):
            raise UserCharactersError.bot_target(user_id=member.id, action=syntax.action)
        return ParsedUserCharactersMentionCommand(
            action=syntax.action,
            character_name=syntax.character_name,
            target_member=member,
        )

    if syntax.action == "list" and syntax.target_user_id is not None:
        member = await resolve_guild_member_by_id(
            context=context,
            user_id=syntax.target_user_id,
        )
        if member is None:
            raise UserCharactersError.member_not_found(user_id=syntax.target_user_id, action="list")
        return ParsedUserCharactersMentionCommand(
            action="list",
            target_member=member,
        )

    return ParsedUserCharactersMentionCommand(
        action=syntax.action,
        character_name=syntax.character_name,
    )
