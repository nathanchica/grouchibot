from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from bot import COMMAND_EDIT_MAX_AGE, GrouchiBot
from cogs.profile import (
    MAX_BIO_LENGTH,
    MAX_IMAGE_BYTES,
    MAX_NICKNAME_LENGTH,
    MISSING_MEMBER_ERROR,
    NICK_FORBIDDEN_ERROR,
    RESET_ALL_FORBIDDEN_ERROR,
    ProfileCog,
    _is_supported_image_bytes,
    _ProfileInputError,
    setup,
)
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.models import ServerConfig
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GUILD_ONLY_ERROR,
)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"png-data"
VALID_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-data"
VALID_GIF = b"GIF89a" + b"gif-data"
VALID_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"webp-data"
_DEFAULT = object()


@pytest.fixture(autouse=True)
def _mock_no_active_timeouts(monkeypatch: pytest.MonkeyPatch):
    async def _no_timeout(*, db, guild_id, user_id, timeout_seconds=None):
        return None

    monkeypatch.setattr("bot.fetch_active_timeout", _no_timeout)


def _make_attachment(
    *,
    content_type: str | None = "image/png",
    size: int | None = None,
    data: bytes = VALID_PNG,
    read_error: Exception | None = None,
) -> MagicMock:
    attachment = MagicMock(spec=discord.Attachment)
    attachment.content_type = content_type
    attachment.size = len(data) if size is None else size
    if read_error is not None:
        attachment.read = AsyncMock(side_effect=read_error)
    else:
        attachment.read = AsyncMock(return_value=data)
    return attachment


def _make_context(
    *,
    guild: MagicMock | object | None = _DEFAULT,
    roles: list[int] | None = None,
    permissions: discord.Permissions | None = None,
    attachments: list[MagicMock] | None = None,
    bot_member_profile: MagicMock | object | None = _DEFAULT,
) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.reply = AsyncMock()
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.author.__str__ = lambda self: "admin#0001"
    context.author.roles = [MagicMock(id=role_id) for role_id in (roles if roles is not None else [999])]
    context.author.guild_permissions = permissions if permissions is not None else discord.Permissions.none()

    context.message = MagicMock(spec=discord.Message)
    context.message.attachments = attachments if attachments is not None else []

    if guild is None:
        context.guild = None
    else:
        context.guild = MagicMock() if guild is _DEFAULT else guild
        context.guild.id = 111
        if bot_member_profile is None:
            context.guild.me = None
        else:
            if bot_member_profile is _DEFAULT:
                context.guild.me = MagicMock()
                context.guild.me.display_name = "grouchibot"
            else:
                context.guild.me = bot_member_profile
            context.guild.me.edit = AsyncMock()

    return context


@pytest.fixture
def profile_cog() -> ProfileCog:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    bot.user = MagicMock(display_name="grouchibot")
    return ProfileCog(bot)


def _assert_safe_reply(context: MagicMock, expected_substring: str | None = None) -> str:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    reply_text = args[0]
    if expected_substring is not None:
        assert expected_substring in reply_text
    return reply_text


def _assert_safe_embed_reply(
    context: MagicMock,
    *,
    expected_title: str,
    expected_color: int,
) -> discord.Embed:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert args == ()
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == expected_title
    assert embed.color is not None and embed.color.value == expected_color
    return embed


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (VALID_PNG, True),
        (VALID_JPEG, True),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", True),
        (b"GIF87a123", True),
        (VALID_GIF, True),
        (VALID_WEBP, True),
        (b"", False),
        (b"not an image", False),
        (b"\x00\x00\x00\x00\x00\x00JFIF", False),
        (b"\x00\x00\x00\x00\x00\x00Exif", False),
        (b"RIFF1234WAVE", False),
    ],
)
def test_is_supported_image_bytes(data: bytes, expected: bool):
    assert _is_supported_image_bytes(data=data) is expected


async def test_setup_registers_profile_cog():
    bot = MagicMock(spec=commands.Bot)
    bot.add_cog = AsyncMock()

    await setup(bot)

    bot.add_cog.assert_awaited_once()
    added_cog = bot.add_cog.await_args.args[0]
    assert isinstance(added_cog, ProfileCog)


async def test_set_avatar_rejects_outside_guild(profile_cog: ProfileCog):
    context = _make_context(guild=None)

    await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, GUILD_ONLY_ERROR)


async def test_set_avatar_fails_closed_when_db_missing():
    bot = MagicMock(spec=commands.Bot)
    bot.db = None
    cog = ProfileCog(bot)
    context = _make_context()

    await cog.set_avatar.callback(cog, context)

    _assert_safe_reply(context, DB_UNAVAILABLE_ERROR)
    context.guild.me.edit.assert_not_called()


async def test_set_avatar_fails_closed_on_config_error(profile_cog: ProfileCog):
    context = _make_context()

    with patch("cogs.profile.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, CONFIG_LOAD_ERROR)
    context.guild.me.edit.assert_not_called()


async def test_set_avatar_rejects_non_admin_even_with_moderate_members(profile_cog: ProfileCog):
    context = _make_context(roles=[555], permissions=discord.Permissions(moderate_members=True))
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, ADMIN_PERMISSION_ERROR)
    context.guild.me.edit.assert_not_called()


async def test_set_avatar_falls_back_to_moderate_members_when_admin_roles_empty(profile_cog: ProfileCog):
    attachment = _make_attachment(content_type="image/png", data=VALID_PNG)
    context = _make_context(
        roles=[],
        permissions=discord.Permissions(moderate_members=True),
        attachments=[attachment],
    )
    config = ServerConfig(server_id="111", admin_role_ids=[])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    context.guild.me.edit.assert_awaited_once_with(
        avatar=VALID_PNG,
        reason="Updated server avatar by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Updated my avatar for this server.")


async def test_set_avatar_rejects_when_bot_member_missing_from_cache(profile_cog: ProfileCog):
    context = _make_context(bot_member_profile=None)
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, MISSING_MEMBER_ERROR)


async def test_set_nick_rejects_when_bot_member_missing_from_cache(profile_cog: ProfileCog):
    context = _make_context(bot_member_profile=None)
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname="NewBot")

    _assert_safe_reply(context, MISSING_MEMBER_ERROR)


async def test_set_avatar_prompts_when_no_attachment(profile_cog: ProfileCog):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, "Please attach an image")
    context.guild.me.edit.assert_not_called()


@pytest.mark.parametrize("bad_extra", ["https://example.com/avatar.png", "something"])
async def test_set_avatar_rejects_links_and_extra_text(profile_cog: ProfileCog, bad_extra: str):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context, extra=bad_extra)

    _assert_safe_reply(context, "links and extra text are not supported")
    context.guild.me.edit.assert_not_called()


@pytest.mark.parametrize("default_arg", ["default", " DEFAULT "])
async def test_set_image_default_directs_user_to_profile_reset_command(profile_cog: ProfileCog, default_arg: str):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context, extra=default_arg)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "profile reset avatar")


async def test_set_avatar_rejects_multiple_attachments(profile_cog: ProfileCog):
    context = _make_context(attachments=[_make_attachment(), _make_attachment()])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "Please attach only one image.")


async def test_set_avatar_rejects_unsupported_content_type_without_downloading(profile_cog: ProfileCog):
    attachment = _make_attachment(content_type="text/plain", data=b"hello")
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    attachment.read.assert_not_called()
    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "PNG, JPEG, GIF, or WEBP")


async def test_set_avatar_rejects_oversized_attachment_before_download(profile_cog: ProfileCog):
    attachment = _make_attachment(content_type="image/png", size=MAX_IMAGE_BYTES + 1)
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    attachment.read.assert_not_called()
    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "too large")


async def test_set_avatar_rejects_oversized_downloaded_bytes(profile_cog: ProfileCog):
    attachment = _make_attachment(
        content_type="image/png",
        size=100,
        data=VALID_PNG + (b"x" * MAX_IMAGE_BYTES),
    )
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    attachment.read.assert_awaited_once()
    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "too large")


async def test_resolve_image_update_returns_bytes_and_raises_on_invalid():
    valid_attachment = _make_attachment(content_type="image/png", data=VALID_PNG)
    assert (
        await ProfileCog._resolve_image_update(
            attachments=[valid_attachment],
            extra=None,
            guild_id=111,
            field_name="avatar",
        )
        == VALID_PNG
    )

    with pytest.raises(_ProfileInputError, match="Use `profile reset banner`"):
        await ProfileCog._resolve_image_update(
            attachments=[],
            extra="default",
            guild_id=111,
            field_name="banner",
        )

    with pytest.raises(_ProfileInputError, match="for my banner"):
        await ProfileCog._resolve_image_update(
            attachments=[],
            extra=None,
            guild_id=111,
            field_name="banner",
        )


async def test_set_avatar_handles_attachment_download_failure(profile_cog: ProfileCog):
    response = MagicMock(status=502, reason="Bad Gateway")
    attachment = _make_attachment(read_error=discord.HTTPException(response, "download failed"))
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "Failed to download")


async def test_set_avatar_rejects_spoofed_image_bytes(profile_cog: ProfileCog):
    attachment = _make_attachment(content_type="image/png", data=b"not actually a png")
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "valid PNG, JPEG, GIF, or WEBP")


@pytest.mark.parametrize(
    ("content_type", "data"),
    [
        ("image/png; charset=utf-8", VALID_PNG),
        ("image/jpeg", VALID_JPEG),
        ("image/gif", VALID_GIF),
        ("image/webp", VALID_WEBP),
        (None, VALID_PNG),
    ],
)
async def test_set_avatar_accepts_valid_image_formats(
    profile_cog: ProfileCog,
    content_type: str | None,
    data: bytes,
):
    attachment = _make_attachment(content_type=content_type, data=data)
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    context.guild.me.edit.assert_awaited_once_with(
        avatar=data,
        reason="Updated server avatar by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Updated my avatar for this server.")


async def test_set_banner_updates_banner(profile_cog: ProfileCog):
    attachment = _make_attachment(content_type="image/png", data=VALID_PNG)
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_banner.callback(profile_cog, context)

    context.guild.me.edit.assert_awaited_once_with(
        banner=VALID_PNG,
        reason="Updated server banner by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Updated my banner for this server.")


async def test_set_banner_prompts_when_missing_attachment(profile_cog: ProfileCog):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_banner.callback(profile_cog, context)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "for my banner")


@pytest.mark.parametrize("bad_nick", [None, "   ", "\u200b"])
async def test_set_nick_rejects_missing_or_invisible_nick(profile_cog: ProfileCog, bad_nick: str | None):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname=bad_nick)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "Please provide a valid nickname")


async def test_set_nick_rejects_too_long_nickname(profile_cog: ProfileCog):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname="a" * (MAX_NICKNAME_LENGTH + 1))

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, f"{MAX_NICKNAME_LENGTH} characters or fewer")


async def test_set_nick_sets_and_escapes_nickname(profile_cog: ProfileCog):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname="  Cool   *Bot*  ")

    context.guild.me.edit.assert_awaited_once_with(
        nick="Cool *Bot*",
        reason="Updated server nickname by admin#0001 (222)",
    )
    _assert_safe_reply(context, r"\*Bot\*")


async def test_set_nick_allows_literal_default_name(profile_cog: ProfileCog):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname="default")

    context.guild.me.edit.assert_awaited_once_with(
        nick="default",
        reason="Updated server nickname by admin#0001 (222)",
    )
    _assert_safe_reply(context, "**default**")


@pytest.mark.parametrize("bad_bio", [None, "  \n\t ", "\u200b\n\u200d"])
async def test_set_bio_rejects_missing_or_invisible_bio(profile_cog: ProfileCog, bad_bio: str | None):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_bio.callback(profile_cog, context, bio=bad_bio)

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "Please provide a valid bio")


async def test_set_bio_rejects_too_long_bio(profile_cog: ProfileCog):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_bio.callback(profile_cog, context, bio="a" * (MAX_BIO_LENGTH + 1))

    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, f"{MAX_BIO_LENGTH} characters or fewer")


async def test_set_bio_preserves_multiline_and_allows_literal_default(profile_cog: ProfileCog):
    context = _make_context()
    literal_default_context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_bio.callback(profile_cog, context, bio="  Line 1\r\nLine 2\x00  ")
        await profile_cog.set_bio.callback(profile_cog, literal_default_context, bio="default")

    context.guild.me.edit.assert_awaited_once_with(
        bio="Line 1\nLine 2",
        reason="Updated server bio by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Updated my bio for this server.")

    literal_default_context.guild.me.edit.assert_awaited_once_with(
        bio="default",
        reason="Updated server bio by admin#0001 (222)",
    )
    _assert_safe_reply(literal_default_context, "Updated my bio for this server.")


async def test_reset_commands_clear_individual_and_all_fields(profile_cog: ProfileCog):
    avatar_context = _make_context()
    banner_context = _make_context()
    nick_context = _make_context()
    bio_context = _make_context()
    all_context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.reset_avatar.callback(profile_cog, avatar_context)
        await profile_cog.reset_banner.callback(profile_cog, banner_context)
        await profile_cog.reset_nick.callback(profile_cog, nick_context)
        await profile_cog.reset_bio.callback(profile_cog, bio_context)
        await profile_cog.reset_all.callback(profile_cog, all_context)

    avatar_context.guild.me.edit.assert_awaited_once_with(
        avatar=None,
        reason="Reset server avatar by admin#0001 (222)",
    )
    _assert_safe_reply(avatar_context, "Reset my avatar to the global default")

    banner_context.guild.me.edit.assert_awaited_once_with(
        banner=None,
        reason="Reset server banner by admin#0001 (222)",
    )
    _assert_safe_reply(banner_context, "Reset my banner to the global default")

    nick_context.guild.me.edit.assert_awaited_once_with(
        nick=None,
        reason="Reset server nickname by admin#0001 (222)",
    )
    _assert_safe_reply(nick_context, "Reset my nickname to the global default")

    bio_context.guild.me.edit.assert_awaited_once_with(
        bio=None,
        reason="Reset server bio by admin#0001 (222)",
    )
    _assert_safe_reply(bio_context, "Reset my bio to the global default")

    all_context.guild.me.edit.assert_awaited_once_with(
        nick=None,
        avatar=None,
        banner=None,
        bio=None,
        reason="Reset server profile by admin#0001 (222)",
    )
    _assert_safe_reply(all_context, "Reset my profile to the global default")


async def test_reset_rejects_non_admin_and_outside_guild(profile_cog: ProfileCog):
    dm_context = _make_context(guild=None)
    user_context = _make_context(roles=[123])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.reset_all.callback(profile_cog, dm_context)
        await profile_cog.reset_avatar.callback(profile_cog, user_context)

    _assert_safe_reply(dm_context, GUILD_ONLY_ERROR)
    _assert_safe_reply(user_context, ADMIN_PERMISSION_ERROR)
    user_context.guild.me.edit.assert_not_called()


async def test_reset_handles_forbidden_errors(profile_cog: ProfileCog):
    nick_context = _make_context()
    all_context = _make_context()
    response = MagicMock(status=403, reason="Forbidden")
    nick_context.guild.me.edit = AsyncMock(side_effect=discord.Forbidden(response, "Missing Permissions"))
    all_context.guild.me.edit = AsyncMock(side_effect=discord.Forbidden(response, "Missing Permissions"))
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.reset_nick.callback(profile_cog, nick_context)
        await profile_cog.reset_all.callback(profile_cog, all_context)

    _assert_safe_reply(nick_context, NICK_FORBIDDEN_ERROR)
    _assert_safe_reply(all_context, RESET_ALL_FORBIDDEN_ERROR)


async def test_set_nick_handles_forbidden_error(profile_cog: ProfileCog):
    context = _make_context()
    response = MagicMock(status=403, reason="Forbidden")
    context.guild.me.edit = AsyncMock(side_effect=discord.Forbidden(response, "Missing Permissions"))
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname="NewBot")

    _assert_safe_reply(context, NICK_FORBIDDEN_ERROR)


@pytest.mark.parametrize(
    ("status", "expected_fragment"),
    [
        (429, "rate-limited"),
        (500, "Discord API error"),
    ],
)
async def test_set_avatar_handles_http_errors(
    profile_cog: ProfileCog,
    status: int,
    expected_fragment: str,
):
    context = _make_context(attachments=[_make_attachment()])
    response = MagicMock(status=status, reason="Error")
    context.guild.me.edit = AsyncMock(side_effect=discord.HTTPException(response, "error"))
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, expected_fragment)


async def test_profile_set_and_reset_groups_show_usage_embed_to_admin_and_reject_non_admin(profile_cog: ProfileCog):
    custom_member = MagicMock()
    custom_member.display_name = "CustomBot"
    admin_profile_context = _make_context(roles=[999], bot_member_profile=custom_member)
    admin_set_context = _make_context(roles=[999], bot_member_profile=None)
    admin_reset_context = _make_context(roles=[999], bot_member_profile=None)
    user_profile_context = _make_context(roles=[123])
    user_set_context = _make_context(roles=[123])
    user_reset_context = _make_context(roles=[123])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.profile_group.callback(profile_cog, admin_profile_context)
        await profile_cog.set_group.callback(profile_cog, admin_set_context)
        await profile_cog.reset_group.callback(profile_cog, admin_reset_context)
        await profile_cog.profile_group.callback(profile_cog, user_profile_context)
        await profile_cog.set_group.callback(profile_cog, user_set_context)
        await profile_cog.reset_group.callback(profile_cog, user_reset_context)

    profile_embed = _assert_safe_embed_reply(
        admin_profile_context,
        expected_title="profile",
        expected_color=EmbedColor.GOLD.hex_value,
    )
    assert profile_embed.footer.text is None
    assert all(not field.inline for field in profile_embed.fields)
    assert [field.name for field in profile_embed.fields] == [
        "@CustomBot profile",
        "@CustomBot profile set <subcommand>",
        "@CustomBot profile reset <subcommand>",
    ]
    assert profile_embed.fields[0].value == (
        "```\n"
        "profile\n"
        "├─ set\n"
        "│  ├─ avatar\n"
        "│  ├─ banner\n"
        "│  ├─ nick\n"
        "│  └─ bio\n"
        "└─ reset\n"
        "   ├─ avatar\n"
        "   ├─ banner\n"
        "   ├─ nick\n"
        "   ├─ bio\n"
        "   └─ all\n"
        "```"
    )

    set_embed = _assert_safe_embed_reply(
        admin_set_context,
        expected_title="profile set",
        expected_color=EmbedColor.GOLD.hex_value,
    )
    assert set_embed.footer.text is None
    assert [field.name for field in set_embed.fields] == [
        "@grouchibot profile set",
        "@grouchibot profile set avatar <attachment>",
        "@grouchibot profile set banner <attachment>",
        "@grouchibot profile set nick <nickname>",
        "@grouchibot profile set bio [description] <text>",
    ]
    assert set_embed.fields[0].value == "```\nprofile set\n├─ avatar\n├─ banner\n├─ nick\n└─ bio\n```"

    reset_embed = _assert_safe_embed_reply(
        admin_reset_context,
        expected_title="profile reset",
        expected_color=EmbedColor.GOLD.hex_value,
    )
    assert reset_embed.footer.text is None
    assert [field.name for field in reset_embed.fields] == [
        "@grouchibot profile reset",
        "@grouchibot profile reset avatar",
        "@grouchibot profile reset banner",
        "@grouchibot profile reset nick",
        "@grouchibot profile reset bio [description]",
        "@grouchibot profile reset all",
    ]
    assert reset_embed.fields[0].value == "```\nprofile reset\n├─ avatar\n├─ banner\n├─ nick\n├─ bio\n└─ all\n```"

    _assert_safe_reply(user_profile_context, ADMIN_PERMISSION_ERROR)
    _assert_safe_reply(user_set_context, ADMIN_PERMISSION_ERROR)
    _assert_safe_reply(user_reset_context, ADMIN_PERMISSION_ERROR)


async def test_profile_group_usage_falls_back_to_default_embed_color_on_error(profile_cog: ProfileCog):
    admin_context = _make_context(roles=[999])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])

    with patch(
        "cogs.profile.get_server_config",
        new=AsyncMock(side_effect=[config, RuntimeError("cache error")]),
    ):
        await profile_cog.set_group.callback(profile_cog, admin_context)

    _assert_safe_embed_reply(
        admin_context,
        expected_title="profile set",
        expected_color=DEFAULT_EMBED_COLOR.hex_value,
    )


async def test_grouchibot_mention_dispatch_for_profile_commands_and_command_not_found():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    await bot.add_cog(ProfileCog(bot))
    assert [cmd.name for cmd in bot.commands] == ["profile"]

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    bot_member_profile = MagicMock(spec=discord.Member)
    bot_member_profile.edit = AsyncMock()
    guild.me = bot_member_profile

    author = MagicMock(spec=discord.Member)
    author.id = 222
    author.bot = False
    author.__str__ = lambda self: "admin#0001"
    author.roles = [MagicMock(id=999)]
    author.guild_permissions = discord.Permissions.none()

    def make_msg(
        content: str,
        attachments: list[MagicMock] | None = None,
        created_at: datetime | None = None,
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = author
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.reply = AsyncMock()
        msg.attachments = attachments or []
        msg.created_at = created_at or datetime.now(UTC)
        msg._state = bot._connection
        return msg

    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    with (
        patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        nick_context = await bot.get_context(make_msg(f"<@{fake_bot_user.id}>   Profile Set Nick   Cool   Name"))
        assert nick_context.valid and nick_context.command.qualified_name == "profile"
        await bot.invoke(nick_context)
        bot_member_profile.edit.assert_awaited_once_with(
            nick="Cool Name",
            reason="Updated server nickname by admin#0001 (222)",
        )
        assert "Cool Name" in mock_reply.await_args.args[0]

        bot_member_profile.edit.reset_mock()
        mock_reply.reset_mock()
        avatar_context = await bot.get_context(
            make_msg(
                f"<@{fake_bot_user.id}> profile set avatar",
                attachments=[_make_attachment(content_type="image/png", data=VALID_PNG)],
            )
        )
        assert avatar_context.valid
        await bot.invoke(avatar_context)
        bot_member_profile.edit.assert_awaited_once_with(
            avatar=VALID_PNG,
            reason="Updated server avatar by admin#0001 (222)",
        )
        assert "Updated my avatar" in mock_reply.await_args.args[0]

        bot_member_profile.edit.reset_mock()
        mock_reply.reset_mock()
        banner_context = await bot.get_context(
            make_msg(
                f"<@{fake_bot_user.id}> profile set banner",
                attachments=[_make_attachment(content_type="image/webp", data=VALID_WEBP)],
            )
        )
        assert banner_context.valid
        await bot.invoke(banner_context)
        bot_member_profile.edit.assert_awaited_once_with(
            banner=VALID_WEBP,
            reason="Updated server banner by admin#0001 (222)",
        )
        assert "Updated my banner" in mock_reply.await_args.args[0]

        bot_member_profile.edit.reset_mock()
        mock_reply.reset_mock()
        bio_context = await bot.get_context(make_msg(f"<@{fake_bot_user.id}> profile set Description Line 1\nLine 2"))
        assert bio_context.valid
        await bot.invoke(bio_context)
        bot_member_profile.edit.assert_awaited_once_with(
            bio="Line 1\nLine 2",
            reason="Updated server bio by admin#0001 (222)",
        )
        assert "Updated my bio" in mock_reply.await_args.args[0]

        bot_member_profile.edit.reset_mock()
        mock_reply.reset_mock()
        reset_desc_context = await bot.get_context(make_msg(f"<@{fake_bot_user.id}> profile reset Description"))
        assert reset_desc_context.valid
        await bot.invoke(reset_desc_context)
        bot_member_profile.edit.assert_awaited_once_with(
            bio=None,
            reason="Reset server bio by admin#0001 (222)",
        )
        assert "Reset my bio" in mock_reply.await_args.args[0]

        bot_member_profile.edit.reset_mock()
        mock_reply.reset_mock()
        reset_all_context = await bot.get_context(make_msg(f"<@{fake_bot_user.id}>   Profile Reset All"))
        assert reset_all_context.valid
        await bot.invoke(reset_all_context)
        bot_member_profile.edit.assert_awaited_once_with(
            nick=None,
            avatar=None,
            banner=None,
            bio=None,
            reason="Reset server profile by admin#0001 (222)",
        )
        assert "Reset my profile" in mock_reply.await_args.args[0]

    # Test unknown top-level commands end-to-end through get_context + on_command_error
    for raw_text, expected_command in (
        (f"<@{fake_bot_user.id}> profie set nick test", "profie"),
        (f"<@{fake_bot_user.id}> test", "test"),
        (f"<@{fake_bot_user.id}> @everyone", "@\u200beveryone"),
        (f"<@{fake_bot_user.id}> {'a' * 80}", f"{'a' * 64}..."),
    ):
        unknown_context = await bot.get_context(make_msg(raw_text))
        assert not unknown_context.valid
        with patch.object(commands.Context, "reply", new=AsyncMock()) as mock_unknown_reply:
            await bot.on_command_error(unknown_context, commands.CommandNotFound(expected_command))
        mock_unknown_reply.assert_awaited_once()
        args, kwargs = mock_unknown_reply.await_args
        assert args == (f'No command called "{expected_command}" found.',)
        assert kwargs["mention_author"] is False
        allowed = kwargs["allowed_mentions"]
        assert isinstance(allowed, discord.AllowedMentions)
        assert not allowed.everyone
        assert not allowed.users
        assert not allowed.roles

    # Empty mention with trailing whitespace should stay ignored
    blank_context = await bot.get_context(make_msg(f"<@{fake_bot_user.id}>   "))
    with patch.object(commands.Context, "reply", new=AsyncMock()) as mock_blank_reply:
        await bot.on_command_error(blank_context, commands.CommandNotFound(""))
    mock_blank_reply.assert_not_called()

    # HTTPException during CommandNotFound reply should not propagate, and other errors delegate to super()
    response = MagicMock(status=403, reason="Forbidden")
    dummy_context = MagicMock(spec=commands.Context)
    dummy_context.invoked_with = "test"
    dummy_context.channel = MagicMock(id=456)
    dummy_context.reply = AsyncMock(side_effect=discord.HTTPException(response, "Missing Send Messages"))
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super_error:
        await bot.on_command_error(dummy_context, commands.CommandNotFound("test"))
        mock_super_error.assert_not_called()

        other_err = commands.CheckFailure("nope")
        await bot.on_command_error(dummy_context, other_err)
        mock_super_error.assert_awaited_once_with(dummy_context, other_err)


async def test_grouchibot_on_message_edit_reprocesses_recent_command_edits():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    await bot.add_cog(ProfileCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    fake_bot_user.display_name = "grouchibot"
    bot._connection.user = fake_bot_user

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    bot_member_profile = MagicMock(spec=discord.Member)
    bot_member_profile.display_name = "grouchibot"
    bot_member_profile.edit = AsyncMock()
    guild.me = bot_member_profile

    author = MagicMock(spec=discord.Member)
    author.id = 222
    author.bot = False
    author.roles = [MagicMock(id=999)]
    author.guild_permissions = discord.Permissions.none()

    def make_msg(
        content: str,
        *,
        attachment_ids: tuple[int, ...] = (),
        created_at: datetime | None = None,
        is_bot: bool = False,
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = MagicMock(spec=discord.Member) if is_bot else author
        if is_bot:
            msg.author.bot = True
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = [MagicMock(id=att_id) for att_id in attachment_ids]
        msg.created_at = created_at or datetime.now(UTC)
        msg._state = bot._connection
        return msg

    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])
    with (
        patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        initial_msg = make_msg(f"<@{fake_bot_user.id}> profile")
        await bot.process_commands(initial_msg)

        edited_msg = make_msg(f"<@{fake_bot_user.id}> profile set")
        await bot.on_message_edit(initial_msg, edited_msg)

        assert mock_reply.await_count == 2
        assert mock_reply.await_args_list[0].kwargs["embed"].title == "profile"
        assert mock_reply.await_args_list[1].kwargs["embed"].title == "profile set"

        # Unchanged content and attachments (e.g., embed unfurl) should be ignored
        mock_reply.reset_mock()
        unfurl_before = make_msg(f"<@{fake_bot_user.id}> profile", attachment_ids=(10,))
        unfurl_after = make_msg(f"<@{fake_bot_user.id}> profile", attachment_ids=(10,))
        await bot.on_message_edit(unfurl_before, unfurl_after)
        mock_reply.assert_not_called()

        # Attachment removal/change should re-process the command
        att_removed = make_msg(f"<@{fake_bot_user.id}> profile set avatar", attachment_ids=())
        att_before = make_msg(f"<@{fake_bot_user.id}> profile set avatar", attachment_ids=(10,))
        await bot.on_message_edit(att_before, att_removed)
        mock_reply.assert_awaited_once()
        assert "Please attach an image" in mock_reply.await_args.args[0]

        # Old message edits (> COMMAND_EDIT_MAX_AGE) should be ignored
        mock_reply.reset_mock()
        stale_before = make_msg("hello")
        stale_after = make_msg(
            f"<@{fake_bot_user.id}> profile",
            created_at=datetime.now(UTC) - COMMAND_EDIT_MAX_AGE - timedelta(seconds=1),
        )
        await bot.on_message_edit(stale_before, stale_after)
        mock_reply.assert_not_called()

        # Bot edits should be ignored
        bot_before = make_msg("hello", is_bot=True)
        bot_after = make_msg(f"<@{fake_bot_user.id}> profile", is_bot=True)
        await bot.on_message_edit(bot_before, bot_after)
        mock_reply.assert_not_called()
