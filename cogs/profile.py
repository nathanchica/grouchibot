import logging
from collections.abc import Callable, Sequence
from typing import Final, Literal

import discord
from discord.ext import commands

from db import DEFAULT_EMBED_COLOR, get_server_config
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GUILD_ONLY_ERROR,
    RATE_LIMITED_ERROR,
)
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.perms import is_server_admin
from utils.text import escape_discord_text, normalize_multiline, normalize_single_line

logger = logging.getLogger(__name__)

MISSING_MEMBER_ERROR: Final[str] = "Could not find my member profile in this server."
NICK_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to change my nickname in this server (requires Change Nickname)."
)
RESET_ALL_FORBIDDEN_ERROR: Final[str] = (
    "I don't have permission to reset my full server profile (changing nickname requires Change Nickname)."
)

MAX_IMAGE_BYTES: Final[int] = 10 * 1024 * 1024
MAX_NICKNAME_LENGTH: Final[int] = 32
MAX_BIO_LENGTH: Final[int] = 190
ALLOWED_IMAGE_CONTENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
    }
)

PROFILE_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="profile",
    summary="Customize or reset my server-specific profile.",
    children=(
        CommandDoc(
            name="set",
            args="<subcommand>",
            summary="Set my server avatar, banner, nickname, or bio.",
            children=(
                CommandDoc(
                    name="avatar",
                    args="<attachment>",
                    summary="Set my server profile picture (PNG, JPEG, GIF, or WEBP, up to 10 MB).",
                ),
                CommandDoc(
                    name="banner",
                    args="<attachment>",
                    summary="Set my server profile banner (PNG, JPEG, GIF, or WEBP, up to 10 MB).",
                ),
                CommandDoc(
                    name="nick",
                    args="<nickname>",
                    summary="Set my server nickname (up to 32 characters).",
                ),
                CommandDoc(
                    name="bio",
                    args="<text>",
                    aliases=("description",),
                    summary="Set my server bio (alias: `description`, up to 190 characters).",
                ),
            ),
        ),
        CommandDoc(
            name="reset",
            args="<subcommand>",
            summary="Reset one or all of my server profile fields to default.",
            children=(
                CommandDoc(name="avatar", summary="Reset my server profile picture."),
                CommandDoc(name="banner", summary="Reset my server profile banner."),
                CommandDoc(name="nick", summary="Reset my server nickname."),
                CommandDoc(
                    name="bio",
                    aliases=("description",),
                    summary="Reset my server bio (alias: `description`).",
                ),
                CommandDoc(name="all", summary="Reset all server profile fields."),
            ),
        ),
    ),
)
_SET_COMMAND_DOCS: Final[CommandDoc] = PROFILE_COMMAND_DOCS.get_child(name="set")
_RESET_COMMAND_DOCS: Final[CommandDoc] = PROFILE_COMMAND_DOCS.get_child(name="reset")


class _ProfileInputError(Exception):
    """Raised when a profile command argument or attachment fails validation."""


def _is_supported_image_bytes(*, data: bytes) -> bool:
    """Returns True if data starts with PNG, JPEG, GIF, or WEBP magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return data.startswith(b"RIFF") and data[8:12] == b"WEBP"


class ProfileCog(commands.Cog):
    """Mention commands for customizing or resetting the bot's per-server profile."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    async def _reply(
        *,
        context: commands.Context,
        message: str | None = None,
        embed: discord.Embed | None = None,
    ) -> None:
        """Replies safely without pinging the caller or expanding user-supplied mentions."""
        kwargs: dict[str, object] = {
            "mention_author": False,
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if embed is not None:
            kwargs["embed"] = embed
        if message is not None:
            await context.reply(message, **kwargs)
            return
        await context.reply(**kwargs)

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
    async def _resolve_image_update(
        *,
        attachments: Sequence[discord.Attachment],
        extra: str | None,
        guild_id: int,
        field_name: Literal["avatar", "banner"],
    ) -> bytes:
        """Validates and reads an attached image for `profile set avatar` or `profile set banner`.

        Raises `_ProfileInputError` with a user-facing message on validation or download failure.
        """
        normalized_extra = extra.strip() if extra else ""
        if normalized_extra.lower() == "default":
            raise _ProfileInputError(
                f"Use `profile reset {field_name}` to reset my {field_name} to the global default."
            )

        if normalized_extra:
            raise _ProfileInputError(
                "Please attach a PNG, JPEG, GIF, or WEBP image (links and extra text are not supported)."
            )

        if not attachments:
            raise _ProfileInputError(f"Please attach an image (PNG, JPEG, GIF, or WEBP) for my {field_name}.")

        if len(attachments) > 1:
            raise _ProfileInputError("Please attach only one image.")

        attachment = attachments[0]
        content_type = (attachment.content_type or "").split(";", 1)[0].strip().lower()
        if content_type and content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
            raise _ProfileInputError("Please attach a PNG, JPEG, GIF, or WEBP image.")

        if attachment.size > MAX_IMAGE_BYTES:
            raise _ProfileInputError("Image is too large (max 10 MB).")

        try:
            image_bytes = await attachment.read()
        except discord.HTTPException as err:
            logger.warning("Failed to download %s attachment in server %s", field_name, guild_id, exc_info=True)
            raise _ProfileInputError("Failed to download the attached image. Please try again.") from err

        if len(image_bytes) > MAX_IMAGE_BYTES:
            raise _ProfileInputError("Image is too large (max 10 MB).")

        if not _is_supported_image_bytes(data=image_bytes):
            raise _ProfileInputError("Please attach a valid PNG, JPEG, GIF, or WEBP image.")

        return image_bytes

    @staticmethod
    def _resolve_nickname_update(*, nickname: str | None) -> str:
        """Validates and normalizes `profile set nick` input.

        Raises `_ProfileInputError` with a user-facing message on invalid input.
        """
        normalized_nick = normalize_single_line(text=nickname) if nickname is not None else None
        if normalized_nick is None:
            raise _ProfileInputError(f"Please provide a valid nickname (max {MAX_NICKNAME_LENGTH} characters).")

        if len(normalized_nick) > MAX_NICKNAME_LENGTH:
            raise _ProfileInputError(f"Nickname must be {MAX_NICKNAME_LENGTH} characters or fewer.")

        return normalized_nick

    @staticmethod
    def _resolve_bio_update(*, bio: str | None) -> str:
        """Validates and normalizes `profile set bio` input.

        Raises `_ProfileInputError` with a user-facing message on invalid input.
        """
        normalized_bio = normalize_multiline(text=bio) if bio is not None else None
        if normalized_bio is None:
            raise _ProfileInputError(f"Please provide a valid bio (max {MAX_BIO_LENGTH} characters).")

        if len(normalized_bio) > MAX_BIO_LENGTH:
            raise _ProfileInputError(f"Bio must be {MAX_BIO_LENGTH} characters or fewer.")

        return normalized_bio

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
        banner: bytes | None = discord.utils.MISSING,
        bio: str | None = discord.utils.MISSING,
    ) -> None:
        """Applies a per-server profile edit and sends user-friendly success or error feedback."""
        edit_fields = {
            key: value
            for key, value in (("nick", nick), ("avatar", avatar), ("banner", banner), ("bio", bio))
            if value is not discord.utils.MISSING
        }
        try:
            await bot_member_profile.edit(**edit_fields, reason=reason)
        except discord.Forbidden:
            await self._reply(context=context, message=forbidden_message)
            return
        except discord.HTTPException as err:
            if err.status == 429:
                logger.warning("Rate-limited while updating bot profile in server %s", context.guild.id)
                await self._reply(context=context, message=RATE_LIMITED_ERROR)
                return
            logger.exception("Discord HTTPException updating bot profile in server %s", context.guild.id)
            await self._reply(
                context=context,
                message="Failed to update my server profile due to a Discord API error. Please try again.",
            )
            return

        await self._reply(context=context, message=success_message)

    async def _set_image_field(
        self,
        *,
        context: commands.Context,
        field_name: Literal["avatar", "banner"],
        extra: str | None,
    ) -> None:
        """Shared handler for `profile set avatar` and `profile set banner` commands."""
        if not await self._authorize_guild_admin(context=context):
            return

        bot_member_profile = await self._get_bot_member_profile(context=context)
        if bot_member_profile is None:
            return

        try:
            image_bytes = await self._resolve_image_update(
                attachments=context.message.attachments,
                extra=extra,
                guild_id=context.guild.id,
                field_name=field_name,
            )
        except _ProfileInputError as err:
            await self._reply(context=context, message=str(err))
            return

        edit_kwargs: dict[str, bytes] = {field_name: image_bytes}
        await self._apply_member_edit(
            context=context,
            bot_member_profile=bot_member_profile,
            reason=f"Updated server {field_name} by {context.author} ({context.author.id})",
            success_message=f"Updated my {field_name} for this server.",
            forbidden_message=f"I don't have permission to update my {field_name} in this server.",
            **edit_kwargs,
        )

    async def _set_text_field(
        self,
        *,
        context: commands.Context,
        field_name: Literal["nick", "bio"],
        label: str,
        resolved_fn: Callable[[], str],
        forbidden_message: str,
        include_value_in_reply: bool = False,
    ) -> None:
        """Shared handler for `profile set nick` and `profile set bio` commands."""
        if not await self._authorize_guild_admin(context=context):
            return

        bot_member_profile = await self._get_bot_member_profile(context=context)
        if bot_member_profile is None:
            return

        try:
            resolved_value = resolved_fn()
        except _ProfileInputError as err:
            await self._reply(context=context, message=str(err))
            return

        success_message = (
            f"Updated my {label} for this server to **{escape_discord_text(text=resolved_value)}**."
            if include_value_in_reply
            else f"Updated my {label} for this server."
        )
        edit_kwargs: dict[str, str] = {field_name: resolved_value}
        await self._apply_member_edit(
            context=context,
            bot_member_profile=bot_member_profile,
            reason=f"Updated server {label} by {context.author} ({context.author.id})",
            success_message=success_message,
            forbidden_message=forbidden_message,
            **edit_kwargs,
        )

    async def _reset_profile_fields(
        self,
        *,
        context: commands.Context,
        fields: tuple[Literal["nick", "avatar", "banner", "bio"], ...],
        label: str,
    ) -> None:
        """Shared handler for `profile reset <field>` and `profile reset all` commands."""
        if not await self._authorize_guild_admin(context=context):
            return

        bot_member_profile = await self._get_bot_member_profile(context=context)
        if bot_member_profile is None:
            return

        if fields == ("nick",):
            forbidden_message = NICK_FORBIDDEN_ERROR
        elif len(fields) > 1:
            forbidden_message = RESET_ALL_FORBIDDEN_ERROR
        else:
            forbidden_message = f"I don't have permission to reset my {label} in this server."

        edit_kwargs: dict[str, None] = dict.fromkeys(fields, None)
        await self._apply_member_edit(
            context=context,
            bot_member_profile=bot_member_profile,
            reason=f"Reset server {label} by {context.author} ({context.author.id})",
            success_message=f"Reset my {label} to the global default for this server.",
            forbidden_message=forbidden_message,
            **edit_kwargs,
        )

    async def _get_embed_color(self, *, context: commands.Context) -> int:
        """Returns the configured embed hex color for the context's server, or the default color."""
        if context.guild is None or self.bot.db is None:
            return DEFAULT_EMBED_COLOR.hex_value
        try:
            config = await get_server_config(db=self.bot.db, server_id=str(context.guild.id))
            return config.embed_color.hex_value
        except Exception:
            logger.warning(
                "Failed to load server config embed color for server %s; using default",
                context.guild.id,
                exc_info=True,
            )
            return DEFAULT_EMBED_COLOR.hex_value

    async def _reply_group_usage(
        self,
        *,
        context: commands.Context,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Authorizes admin access and replies with a tree-formatted command usage embed."""
        if not await self._authorize_guild_admin(context=context):
            return
        embed = build_command_usage_embed(
            doc=doc,
            bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
            command_path=command_path,
            color=await self._get_embed_color(context=context),
        )
        await self._reply(context=context, embed=embed)

    @commands.group(name="profile", invoke_without_command=True, case_insensitive=True)
    async def profile_group(self, context: commands.Context) -> None:
        """Displays available per-server bot profile subcommands."""
        await self._reply_group_usage(
            context=context,
            doc=PROFILE_COMMAND_DOCS,
            command_path="profile",
        )

    @profile_group.group(name="set", invoke_without_command=True, case_insensitive=True)
    async def set_group(self, context: commands.Context) -> None:
        """Displays available `profile set` subcommands."""
        await self._reply_group_usage(
            context=context,
            doc=_SET_COMMAND_DOCS,
            command_path="profile set",
        )

    @set_group.command(name="avatar")
    async def set_avatar(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Sets the bot's per-server avatar from an attached image."""
        await self._set_image_field(context=context, field_name="avatar", extra=extra)

    @set_group.command(name="banner")
    async def set_banner(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Sets the bot's per-server banner from an attached image."""
        await self._set_image_field(context=context, field_name="banner", extra=extra)

    @set_group.command(name="nick")
    async def set_nick(self, context: commands.Context, *, nickname: str | None = None) -> None:
        """Sets the bot's per-server nickname."""
        await self._set_text_field(
            context=context,
            field_name="nick",
            label="nickname",
            resolved_fn=lambda: self._resolve_nickname_update(nickname=nickname),
            forbidden_message=NICK_FORBIDDEN_ERROR,
            include_value_in_reply=True,
        )

    @set_group.command(name="bio", aliases=["description"])
    async def set_bio(self, context: commands.Context, *, bio: str | None = None) -> None:
        """Sets the bot's per-server bio (About Me)."""
        await self._set_text_field(
            context=context,
            field_name="bio",
            label="bio",
            resolved_fn=lambda: self._resolve_bio_update(bio=bio),
            forbidden_message="I don't have permission to update my bio in this server.",
        )

    @profile_group.group(name="reset", invoke_without_command=True, case_insensitive=True)
    async def reset_group(self, context: commands.Context) -> None:
        """Displays available `profile reset` subcommands."""
        await self._reply_group_usage(
            context=context,
            doc=_RESET_COMMAND_DOCS,
            command_path="profile reset",
        )

    @reset_group.command(name="avatar")
    async def reset_avatar(self, context: commands.Context) -> None:
        """Resets the bot's per-server avatar to its global default."""
        await self._reset_profile_fields(context=context, fields=("avatar",), label="avatar")

    @reset_group.command(name="banner")
    async def reset_banner(self, context: commands.Context) -> None:
        """Resets the bot's per-server banner to its global default."""
        await self._reset_profile_fields(context=context, fields=("banner",), label="banner")

    @reset_group.command(name="nick")
    async def reset_nick(self, context: commands.Context) -> None:
        """Resets the bot's per-server nickname to its global default."""
        await self._reset_profile_fields(context=context, fields=("nick",), label="nickname")

    @reset_group.command(name="bio", aliases=["description"])
    async def reset_bio(self, context: commands.Context) -> None:
        """Resets the bot's per-server bio to its global default."""
        await self._reset_profile_fields(context=context, fields=("bio",), label="bio")

    @reset_group.command(name="all")
    async def reset_all(self, context: commands.Context) -> None:
        """Resets all per-server bot profile fields to their global defaults."""
        await self._reset_profile_fields(
            context=context,
            fields=("nick", "avatar", "banner", "bio"),
            label="profile",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ProfileCog(bot))
