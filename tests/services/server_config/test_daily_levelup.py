from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pydantic import ValidationError

from domain.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
    DailyLevelupConfigStatus,
)
from services.context import GuildContext
from services.server_config import common as common_service
from services.server_config import daily_levelup as service
from services.server_config.daily_levelup import (
    get_daily_levelup_missing_channel_permissions,
    get_server_daily_levelup_config,
    is_daily_levelup_channel_cached,
    map_daily_levelup_validation_error,
    preview_daily_levelup_config,
    reset_daily_levelup_config,
    resolve_daily_levelup_missing_channel_permissions,
    resolve_daily_levelup_show_streaks,
    resolve_daily_levelup_status,
    update_daily_levelup_allowed_roles,
    update_daily_levelup_channel,
    update_daily_levelup_message,
    update_daily_levelup_show_streaks,
    validate_daily_levelup_channel,
    validate_daily_levelup_message,
)
from services.server_config.errors import ServerConfigError, ServerConfigErrorCode
from tests.factories import make_daily_levelup_config
from utils.discord import GuildChannelResolution, GuildChannelStatus
from utils.types import UNSET


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=None)
    return guild


def _make_channel(
    *,
    channel_id: int = 777,
    guild_id: int = 111,
    channel_type: discord.ChannelType = discord.ChannelType.text,
    perms: discord.Permissions | None = None,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild_id = guild_id
    channel.guild = MagicMock(id=guild_id)
    channel.type = channel_type
    channel.permissions_for = MagicMock(
        return_value=perms
        or discord.Permissions(
            send_messages=True,
            embed_links=True,
            attach_files=True,
        )
    )
    return channel


def test_resolve_daily_levelup_status_covers_all_states() -> None:
    assert resolve_daily_levelup_status(config=None) is DailyLevelupConfigStatus.DISABLED
    assert resolve_daily_levelup_status(config=make_daily_levelup_config()) is DailyLevelupConfigStatus.DISABLED
    assert (
        resolve_daily_levelup_status(config=make_daily_levelup_config(channel_id=777))
        is DailyLevelupConfigStatus.MISSING_ROLES
    )
    assert (
        resolve_daily_levelup_status(config=make_daily_levelup_config(allowed_role_ids=[999]))
        is DailyLevelupConfigStatus.MISSING_CHANNEL
    )
    assert (
        resolve_daily_levelup_status(config=make_daily_levelup_config(channel_id=777, allowed_role_ids=[999]))
        is DailyLevelupConfigStatus.ACTIVE
    )
    assert resolve_daily_levelup_show_streaks(config=None) is True
    assert resolve_daily_levelup_show_streaks(config=make_daily_levelup_config(show_streaks=True)) is True
    assert resolve_daily_levelup_show_streaks(config=make_daily_levelup_config(show_streaks=False)) is False


def test_validate_daily_levelup_channel_accepts_text_news_and_threads_and_rejects_invalid() -> None:
    assert validate_daily_levelup_channel(channel=None, guild_id=111) is None

    for ch_type in (
        discord.ChannelType.text,
        discord.ChannelType.news,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    ):
        ch = _make_channel(channel_id=777, guild_id=111, channel_type=ch_type)
        assert validate_daily_levelup_channel(channel=ch, guild_id=111) == 777

    with pytest.raises(ServerConfigError) as wrong_guild_exc:
        validate_daily_levelup_channel(channel=_make_channel(guild_id=222), guild_id=111)
    assert wrong_guild_exc.value.code is ServerConfigErrorCode.DAILY_LEVELUP_CHANNEL_INVALID

    with pytest.raises(ServerConfigError) as voice_exc:
        validate_daily_levelup_channel(
            channel=_make_channel(channel_type=discord.ChannelType.voice),
            guild_id=111,
        )
    assert voice_exc.value.code is ServerConfigErrorCode.DAILY_LEVELUP_CHANNEL_INVALID


def test_validate_daily_levelup_message_normalizes_clears_blank_and_enforces_limit() -> None:
    assert validate_daily_levelup_message(raw_message=None) is None
    assert validate_daily_levelup_message(raw_message="   \n\u200b  ") is None
    assert validate_daily_levelup_message(raw_message="  Line 1\nLine 2  ") == "Line 1\nLine 2"

    too_long = "a" * (DAILY_LEVELUP_MESSAGE_MAX_LENGTH + 1)
    with pytest.raises(ServerConfigError) as err:
        validate_daily_levelup_message(raw_message=too_long)
    assert err.value.code is ServerConfigErrorCode.DAILY_LEVELUP_MESSAGE_TOO_LONG

    with pytest.raises(ValidationError) as non_str_exc:
        validate_daily_levelup_message(raw_message=123)  # type: ignore[arg-type]
    assert map_daily_levelup_validation_error(error=non_str_exc.value) is None


def test_get_daily_levelup_missing_channel_permissions_resolves_app_command_channels() -> None:
    guild = _make_guild(guild_id=111)
    live_channel = _make_channel(
        channel_id=777,
        guild_id=111,
        perms=discord.Permissions(send_messages=True, embed_links=False, attach_files=False),
    )
    app_channel = MagicMock(spec=discord.app_commands.AppCommandChannel)
    app_channel.id = 777
    app_channel.resolve = MagicMock(return_value=live_channel)

    assert get_daily_levelup_missing_channel_permissions(
        guild=guild,
        channel_id=777,
        channel=app_channel,
    ) == ("embed_links", "attach_files")

    guild.get_channel_or_thread.return_value = live_channel
    assert get_daily_levelup_missing_channel_permissions(guild=guild, channel_id=777) == (
        "embed_links",
        "attach_files",
    )
    assert is_daily_levelup_channel_cached(guild=guild, channel_id=777) is True
    assert is_daily_levelup_channel_cached(guild=guild, channel_id=None) is False


async def test_resolve_daily_levelup_missing_channel_permissions_uses_cache_then_rest() -> None:
    guild = _make_guild(guild_id=111)
    assert await resolve_daily_levelup_missing_channel_permissions(guild=guild, channel_id=None) == ()

    cached_channel = _make_channel(
        channel_id=777,
        guild_id=111,
        perms=discord.Permissions(send_messages=True, embed_links=False, attach_files=True),
    )
    guild.get_channel_or_thread.return_value = cached_channel
    with patch.object(common_service, "resolve_guild_channel", new=AsyncMock()) as mock_rest:
        assert await resolve_daily_levelup_missing_channel_permissions(guild=guild, channel_id=777) == ("embed_links",)
    mock_rest.assert_not_awaited()

    guild.get_channel_or_thread.return_value = None
    uncached_thread = _make_channel(
        channel_id=888,
        guild_id=111,
        channel_type=discord.ChannelType.private_thread,
        perms=discord.Permissions(send_messages_in_threads=False, embed_links=True, attach_files=True),
    )
    with patch.object(
        common_service,
        "resolve_guild_channel",
        new=AsyncMock(
            return_value=GuildChannelResolution(
                channel_id=888,
                status=GuildChannelStatus.OK,
                channel=uncached_thread,
            )
        ),
    ) as mock_rest:
        assert await resolve_daily_levelup_missing_channel_permissions(guild=guild, channel_id=888) == (
            "send_messages_in_threads",
        )
    mock_rest.assert_awaited_once_with(guild=guild, channel_id=888, require_messageable=False)

    with patch.object(
        common_service,
        "resolve_guild_channel",
        new=AsyncMock(return_value=GuildChannelResolution(channel_id=888, status=GuildChannelStatus.FORBIDDEN)),
    ):
        assert await resolve_daily_levelup_missing_channel_permissions(guild=guild, channel_id=888) == ("view_channel",)


async def test_update_daily_levelup_channel_checks_cached_and_uncached_thread_permissions() -> None:
    now = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    guild = _make_guild(guild_id=111)
    ctx = GuildContext(guild_id=111, guild=guild, curr_time=now)
    saved_config = make_daily_levelup_config(server_id=111, channel_id=777)

    # Uncached thread stub: falls back to resolve_guild_channel to check send_messages_in_threads.
    thread_stub = MagicMock(spec=discord.app_commands.AppCommandThread)
    thread_stub.id = 777
    thread_stub.guild_id = 111
    thread_stub.guild = None
    thread_stub.type = discord.ChannelType.private_thread
    thread_stub.resolve = MagicMock(return_value=None)

    live_thread = _make_channel(
        channel_id=777,
        guild_id=111,
        channel_type=discord.ChannelType.private_thread,
        perms=discord.Permissions(send_messages_in_threads=False, embed_links=True, attach_files=True),
    )

    with (
        patch.object(service, "update_daily_levelup_config", new=AsyncMock(return_value=saved_config)) as mock_update,
        patch.object(
            common_service,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(
                    channel_id=777,
                    status=GuildChannelStatus.OK,
                    channel=live_thread,
                )
            ),
        ) as mock_resolve,
    ):
        result = await update_daily_levelup_channel(ctx=ctx, channel=thread_stub)

    mock_update.assert_awaited_once_with(server_id=111, curr_time=now, channel_id=777)
    mock_resolve.assert_awaited_once_with(guild=guild, channel_id=777, require_messageable=False)
    assert result.config == saved_config
    assert result.missing_permissions == ("send_messages_in_threads",)

    # Clearing channel returns empty missing_permissions without calling resolve_guild_channel.
    cleared_config = make_daily_levelup_config(server_id=111, channel_id=None)
    with patch.object(service, "update_daily_levelup_config", new=AsyncMock(return_value=cleared_config)):
        cleared = await update_daily_levelup_channel(ctx=ctx, channel=None)
    assert cleared.config == cleared_config
    assert cleared.missing_permissions == ()


async def test_update_daily_levelup_roles_message_reset_get_and_preview() -> None:
    now = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    guild = _make_guild(guild_id=111)
    ctx = GuildContext(guild_id=111, guild=guild, curr_time=now)
    member = MagicMock(spec=discord.Member, id=222)
    cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[111, 999], message="Gz!")

    # @everyone (guild_id=111) is allowed and duplicates are collapsed.
    with patch.object(service, "update_daily_levelup_config", new=AsyncMock(return_value=cfg)) as mock_update:
        updated_roles = await update_daily_levelup_allowed_roles(
            ctx=ctx,
            proposed_role_ids=[111, "999", 111],
        )
    assert updated_roles == cfg
    mock_update.assert_awaited_once_with(server_id=111, curr_time=now, allowed_role_ids=[111, 999])

    # Exceeding 25 roles raises DAILY_LEVELUP_TOO_MANY_ROLES.
    with pytest.raises(ServerConfigError) as too_many_exc:
        await update_daily_levelup_allowed_roles(
            ctx=ctx,
            proposed_role_ids=list(range(1, DAILY_LEVELUP_MAX_ALLOWED_ROLES + 2)),
        )
    assert too_many_exc.value.code is ServerConfigErrorCode.DAILY_LEVELUP_TOO_MANY_ROLES

    with patch.object(service, "update_daily_levelup_config", new=AsyncMock(return_value=cfg)) as mock_msg:
        await update_daily_levelup_message(ctx=ctx, message="  Gz!  ")
    mock_msg.assert_awaited_once_with(server_id=111, curr_time=now, message="Gz!")

    disabled_streaks_cfg = make_daily_levelup_config(server_id=111, show_streaks=False)
    with patch.object(
        service,
        "update_daily_levelup_config",
        new=AsyncMock(return_value=disabled_streaks_cfg),
    ) as mock_streaks:
        updated_streaks = await update_daily_levelup_show_streaks(ctx=ctx, show_streaks=False)
    assert updated_streaks == disabled_streaks_cfg
    mock_streaks.assert_awaited_once_with(server_id=111, curr_time=now, show_streaks=False)

    with pytest.raises(ValueError, match="show_streaks must be a boolean"):
        await update_daily_levelup_show_streaks(ctx=ctx, show_streaks=1)  # type: ignore[arg-type]

    with patch.object(service, "get_daily_levelup_config", new=AsyncMock(return_value=cfg)) as mock_get:
        assert await get_server_daily_levelup_config(ctx=ctx) == cfg
    mock_get.assert_awaited_once_with(server_id=111)

    with patch.object(service, "delete_daily_levelup_config", new=AsyncMock(return_value=cfg)) as mock_del:
        assert await reset_daily_levelup_config(ctx=ctx) == cfg
    mock_del.assert_awaited_once_with(server_id=111)

    preview_obj = MagicMock()
    with (
        patch.object(service, "get_daily_levelup_config", new=AsyncMock(return_value=cfg)),
        patch.object(service, "build_daily_levelup_preview", new=AsyncMock(return_value=preview_obj)) as mock_preview,
    ):
        assert await preview_daily_levelup_config(ctx=ctx, member=member, config=UNSET) is preview_obj
    mock_preview.assert_awaited_once_with(guild=guild, member=member, config=cfg, curr_time=now)
