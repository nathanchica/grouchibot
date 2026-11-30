from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from bot import GrouchiBot
from cogs.profile import (
    MAX_AVATAR_BYTES,
    MAX_NICKNAME_LENGTH,
    MISSING_MEMBER_ERROR,
    NICK_FORBIDDEN_ERROR,
    ProfileCog,
    _is_supported_image_bytes,
    _ProfileInputError,
    setup,
)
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
            context.guild.me = MagicMock() if bot_member_profile is _DEFAULT else bot_member_profile
            context.guild.me.edit = AsyncMock()

    return context


@pytest.fixture
def profile_cog() -> ProfileCog:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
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
        nick=discord.utils.MISSING,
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


async def test_set_avatar_prompts_when_no_attachment_or_option(profile_cog: ProfileCog):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    _assert_safe_reply(context, "Please attach an image")
    context.guild.me.edit.assert_not_called()


@pytest.mark.parametrize("bad_option", ["https://example.com/avatar.png", "something"])
async def test_set_avatar_rejects_links_and_unknown_text(profile_cog: ProfileCog, bad_option: str):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context, option=bad_option)

    _assert_safe_reply(context, "links are not supported")
    context.guild.me.edit.assert_not_called()


@pytest.mark.parametrize("default_arg", ["default", " DEFAULT "])
async def test_set_avatar_default_resets_avatar_to_global(profile_cog: ProfileCog, default_arg: str):
    context = _make_context(attachments=[])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context, option=default_arg)

    context.guild.me.edit.assert_awaited_once_with(
        nick=discord.utils.MISSING,
        avatar=None,
        reason="Reset server avatar by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Reset my avatar to the global default")


async def test_set_avatar_default_rejects_combined_attachment(profile_cog: ProfileCog):
    attachment = _make_attachment()
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context, option="default")

    attachment.read.assert_not_called()
    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "Do not attach an image")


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
    attachment = _make_attachment(content_type="image/png", size=MAX_AVATAR_BYTES + 1)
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
        data=VALID_PNG + (b"x" * MAX_AVATAR_BYTES),
    )
    context = _make_context(attachments=[attachment])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_avatar.callback(profile_cog, context)

    attachment.read.assert_awaited_once()
    context.guild.me.edit.assert_not_called()
    _assert_safe_reply(context, "too large")


async def test_resolve_avatar_update_returns_bytes_or_none_and_raises_on_invalid():
    valid_attachment = _make_attachment(content_type="image/png", data=VALID_PNG)
    assert (
        await ProfileCog._resolve_avatar_update(
            attachments=[valid_attachment],
            option=None,
            guild_id=111,
        )
        == VALID_PNG
    )
    assert (
        await ProfileCog._resolve_avatar_update(
            attachments=[],
            option="default",
            guild_id=111,
        )
        is None
    )

    with pytest.raises(_ProfileInputError, match="Please attach an image"):
        await ProfileCog._resolve_avatar_update(attachments=[], option=None, guild_id=111)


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
        nick=discord.utils.MISSING,
        avatar=data,
        reason="Updated server avatar by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Updated my avatar for this server.")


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
        avatar=discord.utils.MISSING,
        reason="Updated server nickname by admin#0001 (222)",
    )
    _assert_safe_reply(context, r"\*Bot\*")


async def test_set_nick_default_resets_nickname(profile_cog: ProfileCog):
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_nick.callback(profile_cog, context, nickname=" DEFAULT ")

    context.guild.me.edit.assert_awaited_once_with(
        nick=None,
        avatar=discord.utils.MISSING,
        reason="Reset server nickname by admin#0001 (222)",
    )
    _assert_safe_reply(context, "Reset my nickname to the global default")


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


async def test_set_group_shows_usage_to_admin_and_rejects_non_admin(profile_cog: ProfileCog):
    admin_context = _make_context(roles=[999], bot_member_profile=None)
    user_context = _make_context(roles=[123])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)):
        await profile_cog.set_group.callback(profile_cog, admin_context)
        await profile_cog.set_group.callback(profile_cog, user_context)

    _assert_safe_reply(admin_context, "set avatar")
    _assert_safe_reply(user_context, ADMIN_PERMISSION_ERROR)


async def test_grouchibot_mention_dispatch_whitespace_case_and_command_not_found():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    await bot.add_cog(ProfileCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    bot_member_profile = MagicMock(spec=discord.Member)
    bot_member_profile.edit = AsyncMock()
    guild.me = bot_member_profile

    author = MagicMock(spec=discord.Member)
    author.id = 222
    author.__str__ = lambda self: "admin#0001"
    author.roles = [MagicMock(id=999)]
    author.guild_permissions = discord.Permissions.none()

    message = MagicMock(spec=discord.Message)
    message.content = f"<@{fake_bot_user.id}>   Set Nick   Cool   Name"
    message.author = author
    message.guild = guild
    message.channel = MagicMock(spec=discord.TextChannel)
    message.reply = AsyncMock()
    message.attachments = []
    message._state = bot._connection

    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    with (
        patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        context = await bot.get_context(message)
        assert context.valid
        assert context.command is not None
        assert context.command.qualified_name == "set"
        await bot.invoke(context)

    bot_member_profile.edit.assert_awaited_once_with(
        nick="Cool Name",
        avatar=discord.utils.MISSING,
        reason="Updated server nickname by admin#0001 (222)",
    )
    mock_reply.assert_awaited_once()
    assert "Cool Name" in mock_reply.await_args.args[0]

    # Also test `@bot set avatar` end-to-end through `bot.get_context` + `bot.invoke`
    bot_member_profile.edit.reset_mock()
    avatar_msg = MagicMock(spec=discord.Message)
    avatar_msg.content = f"<@{fake_bot_user.id}> set avatar"
    avatar_msg.author = author
    avatar_msg.guild = guild
    avatar_msg.channel = message.channel
    avatar_msg.attachments = [_make_attachment(content_type="image/png", data=VALID_PNG)]
    avatar_msg._state = bot._connection

    with (
        patch("cogs.profile.get_server_config", new=AsyncMock(return_value=config)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_avatar_reply,
    ):
        avatar_context = await bot.get_context(avatar_msg)
        assert avatar_context.valid
        await bot.invoke(avatar_context)

    bot_member_profile.edit.assert_awaited_once_with(
        nick=discord.utils.MISSING,
        avatar=VALID_PNG,
        reason="Updated server avatar by admin#0001 (222)",
    )
    mock_avatar_reply.assert_awaited_once()
    assert "Updated my avatar" in mock_avatar_reply.await_args.args[0]

    # Casual @bot mention should be silently ignored in on_command_error
    dummy_context = MagicMock(spec=commands.Context)
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super_error:
        await bot.on_command_error(dummy_context, commands.CommandNotFound("hello"))
        mock_super_error.assert_not_called()

        other_err = commands.CheckFailure("nope")
        await bot.on_command_error(dummy_context, other_err)
        mock_super_error.assert_awaited_once_with(dummy_context, other_err)
