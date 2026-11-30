import logging
from collections.abc import Sequence
from typing import Final

import discord
from discord.ext import commands

from db import get_server_config
from utils.perms import is_server_admin
from utils.text import escape_discord_text, normalize_single_line

logger = logging.getLogger(__name__)

GUILD_ONLY_ERROR: Final[str] = "This command can only be used within a server."
ADMIN_PERMISSION_ERROR: Final[str] = "You do not have permission to use this command."
DB_UNAVAILABLE_ERROR: Final[str] = "Bot database is not configured. Cannot verify server admin permissions."
CONFIG_LOAD_ERROR: Final[str] = "Failed to verify your server admin permissions. Please try again later."
MISSING_MEMBER_ERROR: Final[str] = "Could not find my member profile in this server."
NICK_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to change my nickname in this server (requires Change Nickname)."
)

MAX_AVATAR_BYTES: Final[int] = 10 * 1024 * 1024
MAX_NICKNAME_LENGTH: Final[int] = 32
ALLOWED_AVATAR_CONTENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
    }
)


class _ProfileInputError(Exception):
    """Raised when a profile command argument or attachment fails validation."""


def _is_supported_image_bytes(*, data: bytes) -> bool:
    """Returns True if data starts with PNG, JPEG, GIF, or WEBP magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff") or data[6:10] in (b"JFIF", b"Exif"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return data.startswith(b"RIFF") and data[8:12] == b"WEBP"


class ProfileCog(commands.Cog):
    """Mention commands for customizing the bot's per-server profile."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    async def _reply(*, context: commands.Context, message: str) -> None:
        """Replies safely without pinging the caller or expanding user-supplied mentions."""
        await context.reply(
            message,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _authorize_guild_admin(self, *, context: commands.Context) -> bool:
        """Validates guild context, DB availability, and server admin authorization."""
        if context.guild is None:
            await self._reply(context=context, message=GUILD_ONLY_ERROR)
            return False

        if self.bot.db is None:
            logger.error("Profile command rejected in server %s: bot.db is None", context.guild.id)
            await self._reply(context=context, message=DB_UNAVAILABLE_ERROR)
            return False

        try:
            config = await get_server_config(db=self.bot.db, server_id=str(context.guild.id))
        except Exception:
            logger.exception("Failed to load server config for server %s", context.guild.id)
            await self._reply(context=context, message=CONFIG_LOAD_ERROR)
            return False

        if not is_server_admin(user=context.author, admin_role_ids=config.admin_role_ids):
            await self._reply(context=context, message=ADMIN_PERMISSION_ERROR)
            return False

        return True

    async def _get_bot_member_profile(self, *, context: commands.Context) -> discord.Member | None:
        """Returns the bot's cached Member for the guild, or None after sending an error reply."""
        bot_member_profile = context.guild.me
        if bot_member_profile is None:
            logger.warning("Bot member missing from guild cache for server %s", context.guild.id)
            await self._reply(context=context, message=MISSING_MEMBER_ERROR)
            return None
        return bot_member_profile

    @staticmethod
    async def _resolve_avatar_update(
        *,
        attachments: Sequence[discord.Attachment],
        option: str | None,
        guild_id: int,
    ) -> bytes | None:
        """Validates and reads `set avatar` inputs, returning image bytes or None to reset.

        Raises `_ProfileInputError` with a user-facing message on validation or download failure.
        """
        normalized_option = option.strip() if option else ""

        if normalized_option.lower() == "default":
            if attachments:
                raise _ProfileInputError("Do not attach an image when resetting my avatar to `default`.")
            return None

        if normalized_option:
            raise _ProfileInputError(
                "Please attach a PNG, JPEG, GIF, or WEBP image (links are not supported), "
                "or pass `default` to reset my avatar."
            )

        if not attachments:
            raise _ProfileInputError(
                "Please attach an image (PNG, JPEG, GIF, or WEBP) or pass `default` to reset my avatar."
            )

        if len(attachments) > 1:
            raise _ProfileInputError("Please attach only one image.")

        attachment = attachments[0]
        content_type = (attachment.content_type or "").split(";", 1)[0].strip().lower()
        if content_type and content_type not in ALLOWED_AVATAR_CONTENT_TYPES:
            raise _ProfileInputError("Please attach a PNG, JPEG, GIF, or WEBP image.")

        if attachment.size > MAX_AVATAR_BYTES:
            raise _ProfileInputError("Image is too large (max 10 MB).")

        try:
            avatar_bytes = await attachment.read()
        except discord.HTTPException as err:
            logger.warning("Failed to download avatar attachment in server %s", guild_id, exc_info=True)
            raise _ProfileInputError("Failed to download the attached image. Please try again.") from err

        if len(avatar_bytes) > MAX_AVATAR_BYTES:
            raise _ProfileInputError("Image is too large (max 10 MB).")

        if not _is_supported_image_bytes(data=avatar_bytes):
            raise _ProfileInputError("Please attach a valid PNG, JPEG, GIF, or WEBP image.")

        return avatar_bytes

    @staticmethod
    def _resolve_nickname_update(*, nickname: str | None) -> str | None:
        """Validates and normalizes `set nick` input, returning a nickname or None to reset.

        Raises `_ProfileInputError` with a user-facing message on invalid input.
        """
        normalized_nick = normalize_single_line(text=nickname) if nickname is not None else None
        if normalized_nick is None:
            raise _ProfileInputError(
                f"Please provide a valid nickname (max {MAX_NICKNAME_LENGTH} characters) or pass `default` to reset it."
            )

        if normalized_nick.lower() == "default":
            return None

        if len(normalized_nick) > MAX_NICKNAME_LENGTH:
            raise _ProfileInputError(f"Nickname must be {MAX_NICKNAME_LENGTH} characters or fewer.")

        return normalized_nick

    async def _apply_member_edit(
        self,
        *,
        context: commands.Context,
        bot_member_profile: discord.Member,
        reason: str,
        success_message: str,
        forbidden_message: str,
        nick: str | None = discord.utils.MISSING,
        avatar: bytes | None = discord.utils.MISSING,
    ) -> None:
        """Applies a per-server profile edit and sends user-friendly success or error feedback."""
        try:
            await bot_member_profile.edit(nick=nick, avatar=avatar, reason=reason)
        except discord.Forbidden:
            await self._reply(context=context, message=forbidden_message)
            return
        except discord.HTTPException as err:
            if err.status == 429:
                logger.warning("Rate-limited while updating bot profile in server %s", context.guild.id)
                await self._reply(
                    context=context,
                    message="I'm being rate-limited by Discord right now. Please try again in a little while.",
                )
                return
            logger.exception("Discord HTTPException updating bot profile in server %s", context.guild.id)
            await self._reply(
                context=context,
                message="Failed to update my server profile due to a Discord API error. Please try again.",
            )
            return

        await self._reply(context=context, message=success_message)

    @commands.group(name="set", invoke_without_command=True, case_insensitive=True)
    async def set_group(self, context: commands.Context) -> None:
        """Displays available per-server profile customization subcommands."""
        if not await self._authorize_guild_admin(context=context):
            return
        await self._reply(
            context=context,
            message="Available subcommands: `set avatar <attachment | default>` and `set nick <nickname | default>`.",
        )

    @set_group.command(name="avatar")
    async def set_avatar(self, context: commands.Context, *, option: str | None = None) -> None:
        """Sets or resets the bot's per-server avatar from an attached image."""
        if not await self._authorize_guild_admin(context=context):
            return

        bot_member_profile = await self._get_bot_member_profile(context=context)
        if bot_member_profile is None:
            return

        try:
            avatar_bytes = await self._resolve_avatar_update(
                attachments=context.message.attachments,
                option=option,
                guild_id=context.guild.id,
            )
        except _ProfileInputError as err:
            await self._reply(context=context, message=str(err))
            return

        action = "Reset" if avatar_bytes is None else "Updated"
        success_message = (
            "Reset my avatar to the global default for this server."
            if avatar_bytes is None
            else "Updated my avatar for this server."
        )
        await self._apply_member_edit(
            context=context,
            bot_member_profile=bot_member_profile,
            avatar=avatar_bytes,
            reason=f"{action} server avatar by {context.author} ({context.author.id})",
            success_message=success_message,
            forbidden_message="I don't have permission to update my avatar in this server.",
        )

    @set_group.command(name="nick")
    async def set_nick(self, context: commands.Context, *, nickname: str | None = None) -> None:
        """Sets or resets the bot's per-server nickname."""
        if not await self._authorize_guild_admin(context=context):
            return

        bot_member_profile = await self._get_bot_member_profile(context=context)
        if bot_member_profile is None:
            return

        try:
            resolved_nick = self._resolve_nickname_update(nickname=nickname)
        except _ProfileInputError as err:
            await self._reply(context=context, message=str(err))
            return

        if resolved_nick is None:
            await self._apply_member_edit(
                context=context,
                bot_member_profile=bot_member_profile,
                nick=None,
                reason=f"Reset server nickname by {context.author} ({context.author.id})",
                success_message="Reset my nickname to the global default for this server.",
                forbidden_message=NICK_FORBIDDEN_ERROR,
            )
            return

        safe_nick = escape_discord_text(text=resolved_nick)
        await self._apply_member_edit(
            context=context,
            bot_member_profile=bot_member_profile,
            nick=resolved_nick,
            reason=f"Updated server nickname by {context.author} ({context.author.id})",
            success_message=f"Updated my nickname for this server to **{safe_nick}**.",
            forbidden_message=NICK_FORBIDDEN_ERROR,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ProfileCog(bot))
