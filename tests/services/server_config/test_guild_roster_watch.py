import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.classicrank.constants import CLASSICRANK_GUILD_NAME_MAX_LENGTH
from data.classicrank.types import ClassicRankGuild, ClassicRankGuildRosterMember
from data.common.errors import DuplicateRecordError, GuildRosterWatchCapacityError
from data.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from services.classicrank.constants import CLASSICRANK_GUILD_CLOSE_MATCHES_MAX
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import ClassicRankGuildSearchResult
from services.context import GuildContext
from services.server_config import common as common_service
from services.server_config import guild_roster_watch as service
from services.server_config.errors import ServerConfigError, ServerConfigErrorCode
from services.server_config.guild_roster_watch import (
    FoundWatchedGuildRegistration,
    GuildRosterWatchConfigStatus,
    NotFoundWatchedGuildRegistration,
    UnavailableWatchedGuildRegistration,
    confirm_register_watched_guild,
    ensure_guild_roster_watch_enabled,
    get_guild_roster_watch_missing_channel_permissions,
    get_server_guild_roster_watch_config,
    is_guild_roster_watch_channel_cached,
    is_guild_roster_watch_enabled,
    prepare_register_watched_guild,
    remove_watched_guild,
    reset_guild_roster_watch_config,
    resolve_guild_roster_watch_missing_channel_permissions,
    resolve_guild_roster_watch_status,
    update_guild_roster_watch_channel,
    validate_guild_roster_watch_channel,
    validate_removable_watched_guild_name,
    validate_watched_guild_name,
)
from tests.factories import make_guild_roster_watch_config, make_watched_guild
from utils.discord import GuildChannelResolution, GuildChannelStatus
from utils.lock import KeyedAsyncLock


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
            view_channel=True,
            send_messages=True,
            embed_links=True,
        )
    )
    return channel


def _make_cr_guild(
    *,
    name: str = "ChaneI",
    display_name: str | None = "Chanel",
    world: str = "windia",
) -> ClassicRankGuild:
    return ClassicRankGuild(
        world=world,
        name=name,
        display_name=display_name,
        members=1,
        roster=(ClassicRankGuildRosterMember(name="Lumi", world=world, level=54),),
    )


def _make_mock_cr_client() -> MagicMock:
    client = MagicMock()
    client.fetch_guild = AsyncMock()
    client.search_guild_matches = AsyncMock()
    client.sleep_read_pace = AsyncMock()
    return client


def test_feature_gate_checks_classicrank_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_guild_roster_watch_enabled() is False
    with pytest.raises(ServerConfigError) as err:
        ensure_guild_roster_watch_enabled()
    assert err.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_DISABLED

    for blank in ("", "   \t  "):
        monkeypatch.setenv("CLASSICRANK_API_KEY", blank)
        assert is_guild_roster_watch_enabled() is False
        assert is_guild_roster_watch_enabled(api_key=blank) is False

    assert is_guild_roster_watch_enabled(api_key="crk_override") is True
    ensure_guild_roster_watch_enabled(api_key="crk_override")

    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_env")
    assert is_guild_roster_watch_enabled() is True
    ensure_guild_roster_watch_enabled()


async def test_disabled_gate_blocks_all_mutating_and_prepare_services_without_db_or_api_calls() -> None:
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111), curr_time=datetime(2026, 12, 23, tzinfo=UTC))
    cr_client = _make_mock_cr_client()
    cr_guild = _make_cr_guild()

    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock()) as mock_get,
        patch.object(service, "update_guild_roster_watch_config", new=AsyncMock()) as mock_update,
        patch.object(service, "persist_register_watched_guild", new=AsyncMock()) as mock_register,
        patch.object(service, "delete_watched_guild", new=AsyncMock()) as mock_remove,
        patch.object(service, "delete_guild_roster_watch_config", new=AsyncMock()) as mock_delete,
    ):
        for coro in (
            update_guild_roster_watch_channel(ctx=ctx, channel=None),
            prepare_register_watched_guild(ctx=ctx, raw_name="ChaneI", client=cr_client),
            confirm_register_watched_guild(ctx=ctx, guild=cr_guild),
            remove_watched_guild(ctx=ctx, guild_name="ChaneI"),
            reset_guild_roster_watch_config(ctx=ctx),
        ):
            with pytest.raises(ServerConfigError) as err:
                await coro
            assert err.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_DISABLED

    mock_get.assert_not_awaited()
    mock_update.assert_not_awaited()
    mock_register.assert_not_awaited()
    mock_remove.assert_not_awaited()
    mock_delete.assert_not_awaited()
    cr_client.fetch_guild.assert_not_awaited()
    cr_client.search_guild_matches.assert_not_awaited()


def test_resolve_guild_roster_watch_status_covers_all_states() -> None:
    assert resolve_guild_roster_watch_status(config=None) is GuildRosterWatchConfigStatus.DISABLED
    assert resolve_guild_roster_watch_status(config=make_guild_roster_watch_config()) is (
        GuildRosterWatchConfigStatus.DISABLED
    )
    assert (
        resolve_guild_roster_watch_status(config=make_guild_roster_watch_config(channel_id=777))
        is GuildRosterWatchConfigStatus.MISSING_GUILDS
    )
    assert (
        resolve_guild_roster_watch_status(config=make_guild_roster_watch_config(guild_names=("ChaneI",)))
        is GuildRosterWatchConfigStatus.MISSING_CHANNEL
    )
    assert (
        resolve_guild_roster_watch_status(
            config=make_guild_roster_watch_config(channel_id=777, guild_names=("ChaneI",))
        )
        is GuildRosterWatchConfigStatus.ACTIVE
    )


def test_validate_guild_roster_watch_channel_accepts_text_news_and_threads_and_rejects_invalid() -> None:
    assert validate_guild_roster_watch_channel(channel=None, guild_id=111) is None

    for ch_type in (
        discord.ChannelType.text,
        discord.ChannelType.news,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
        discord.ChannelType.news_thread,
    ):
        ch = _make_channel(channel_id=777, guild_id=111, channel_type=ch_type)
        assert validate_guild_roster_watch_channel(channel=ch, guild_id=111) == 777

    with pytest.raises(ServerConfigError) as wrong_guild_exc:
        validate_guild_roster_watch_channel(channel=_make_channel(guild_id=222), guild_id=111)
    assert wrong_guild_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_CHANNEL_INVALID

    with pytest.raises(ServerConfigError) as voice_exc:
        validate_guild_roster_watch_channel(
            channel=_make_channel(channel_type=discord.ChannelType.voice),
            guild_id=111,
        )
    assert voice_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_CHANNEL_INVALID


def test_get_guild_roster_watch_missing_channel_permissions_resolves_app_command_channels() -> None:
    guild = _make_guild(guild_id=111)
    live_channel = _make_channel(
        channel_id=777,
        guild_id=111,
        perms=discord.Permissions(view_channel=False, send_messages=True, embed_links=False),
    )
    app_channel = MagicMock(spec=discord.app_commands.AppCommandChannel)
    app_channel.id = 777
    app_channel.resolve = MagicMock(return_value=live_channel)

    assert get_guild_roster_watch_missing_channel_permissions(
        guild=guild,
        channel_id=777,
        channel=app_channel,
    ) == ("view_channel", "embed_links")

    guild.get_channel_or_thread.return_value = live_channel
    assert get_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=777) == (
        "view_channel",
        "embed_links",
    )
    assert is_guild_roster_watch_channel_cached(guild=guild, channel_id=777) is True
    assert is_guild_roster_watch_channel_cached(guild=guild, channel_id=None) is False


async def test_resolve_guild_roster_watch_missing_channel_permissions_uses_cache_then_rest() -> None:
    guild = _make_guild(guild_id=111)
    assert await resolve_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=None) == ()

    cached_channel = _make_channel(
        channel_id=777,
        guild_id=111,
        perms=discord.Permissions(view_channel=True, send_messages=True, embed_links=False),
    )
    guild.get_channel_or_thread.return_value = cached_channel
    with patch.object(common_service, "resolve_guild_channel", new=AsyncMock()) as mock_rest:
        assert await resolve_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=777) == (
            "embed_links",
        )
    mock_rest.assert_not_awaited()

    guild.get_channel_or_thread.return_value = None
    uncached_thread = _make_channel(
        channel_id=888,
        guild_id=111,
        channel_type=discord.ChannelType.private_thread,
        perms=discord.Permissions(view_channel=False, send_messages_in_threads=False, embed_links=True),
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
        assert await resolve_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=888) == (
            "view_channel",
            "send_messages_in_threads",
        )
    mock_rest.assert_awaited_once_with(guild=guild, channel_id=888, require_messageable=False)

    # HTTP 403 on an uncached private thread reports missing view_channel rather than a false all-clear.
    with patch.object(
        common_service,
        "resolve_guild_channel",
        new=AsyncMock(return_value=GuildChannelResolution(channel_id=888, status=GuildChannelStatus.FORBIDDEN)),
    ):
        assert await resolve_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=888) == (
            "view_channel",
        )

    for status in (GuildChannelStatus.TRANSIENT_ERROR, GuildChannelStatus.HTTP_ERROR):
        with patch.object(
            common_service,
            "resolve_guild_channel",
            new=AsyncMock(return_value=GuildChannelResolution(channel_id=888, status=status)),
        ):
            assert await resolve_guild_roster_watch_missing_channel_permissions(guild=guild, channel_id=888) == ()


async def test_update_guild_roster_watch_channel_checks_permissions_and_clears_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    now = datetime(2026, 12, 23, 1, 0, tzinfo=UTC)
    guild = _make_guild(guild_id=111)
    ctx = GuildContext(guild_id=111, guild=guild, curr_time=now)
    saved_config = make_guild_roster_watch_config(server_id=111, channel_id=777)
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()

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
        perms=discord.Permissions(view_channel=True, send_messages_in_threads=False, embed_links=True),
    )

    with (
        patch.object(service, "update_guild_roster_watch_config", new=AsyncMock(return_value=saved_config)) as mock_upd,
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
        result = await update_guild_roster_watch_channel(ctx=ctx, channel=thread_stub, locks=locks)

    mock_upd.assert_awaited_once_with(server_id=111, curr_time=now, channel_id=777)
    mock_resolve.assert_awaited_once_with(guild=guild, channel_id=777, require_messageable=False)
    assert result.config == saved_config
    assert result.missing_permissions == ("send_messages_in_threads",)
    assert len(locks) == 0

    cleared_config = make_guild_roster_watch_config(server_id=111, channel_id=None)
    with (
        patch.object(service, "update_guild_roster_watch_config", new=AsyncMock(return_value=cleared_config)),
        patch.object(common_service, "resolve_guild_channel", new=AsyncMock()) as mock_clear_resolve,
    ):
        cleared = await update_guild_roster_watch_channel(ctx=ctx, channel=None, locks=locks)
    assert cleared.config == cleared_config
    assert cleared.missing_permissions == ()
    mock_clear_resolve.assert_not_awaited()


def test_validate_watched_guild_name_handles_valid_missing_too_long_invalid_and_type_error() -> None:
    assert validate_watched_guild_name(raw_name="  Maple   Squad  ") == "Maple Squad"
    assert validate_watched_guild_name(raw_name="Cafe\u0301") == "Caf\u00e9"

    for missing in (None, "", "   "):
        with pytest.raises(ServerConfigError) as missing_exc:
            validate_watched_guild_name(raw_name=missing)
        assert missing_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_MISSING

    with pytest.raises(ServerConfigError) as long_exc:
        validate_watched_guild_name(raw_name="A" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1))
    assert long_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_TOO_LONG

    for invalid in ("a\nb", "a\tb", "a\x00b", "a\u200db", "a/b", "a\\b", "a?b", "a#b", "a%b", ".", ".."):
        with pytest.raises(ServerConfigError) as invalid_exc:
            validate_watched_guild_name(raw_name=invalid)
        assert invalid_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_INVALID

    with pytest.raises(TypeError):
        validate_watched_guild_name(raw_name=123)


def test_validate_removable_watched_guild_name_is_permissive_and_bounded() -> None:
    assert validate_removable_watched_guild_name(raw_name="  Legacy/Name  ") == "Legacy/Name"
    assert validate_removable_watched_guild_name(raw_name="Cafe\u0301") == "Caf\u00e9"

    for missing in (None, "", "   ", "\u200b"):
        with pytest.raises(ServerConfigError) as missing_exc:
            validate_removable_watched_guild_name(raw_name=missing)
        assert missing_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_MISSING

    with pytest.raises(ServerConfigError) as long_exc:
        validate_removable_watched_guild_name(raw_name="A" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1))
    assert long_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_TOO_LONG

    with pytest.raises(TypeError):
        validate_removable_watched_guild_name(raw_name=123)


async def test_prepare_register_watched_guild_found_preserves_canonical_and_display_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    now = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111), curr_time=now)
    cr_guild = _make_cr_guild(name="ChaneI", display_name="Chanel")
    cr_client = _make_mock_cr_client()
    cr_client.fetch_guild.return_value = cr_guild

    with patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)):
        result = await prepare_register_watched_guild(ctx=ctx, raw_name="chanei", client=cr_client)

    assert isinstance(result, FoundWatchedGuildRegistration)
    assert result.guild is cr_guild
    assert result.guild.name == "ChaneI"
    assert result.guild.display_name == "Chanel"
    assert result.fetched_at == now
    cr_client.fetch_guild.assert_awaited_once_with(name="chanei", world="windia")


async def test_prepare_register_watched_guild_rejects_duplicates_and_capacity_before_api_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111))
    cr_client = _make_mock_cr_client()

    # Duplicate pre-check (case-insensitive NFC).
    existing = make_guild_roster_watch_config(server_id=111, guild_names=("Caf\u00e9",))
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=existing)),
        pytest.raises(ServerConfigError) as dup_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="CAFE\u0301", client=cr_client)
    assert dup_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED
    cr_client.fetch_guild.assert_not_awaited()

    # Capacity pre-check at 10/10 guilds.
    full_config = make_guild_roster_watch_config(
        server_id=111,
        guild_names=tuple(f"Guild{i}" for i in range(GUILD_ROSTER_WATCH_MAX_GUILDS)),
    )
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=full_config)),
        pytest.raises(ServerConfigError) as cap_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="NewGuild", client=cr_client)
    assert cap_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_TOO_MANY_GUILDS
    cr_client.fetch_guild.assert_not_awaited()

    # Re-submitting an existing guild at 10/10 reports duplicate rather than capacity error.
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=full_config)),
        pytest.raises(ServerConfigError) as dup_at_cap_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="guild0", client=cr_client)
    assert dup_at_cap_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED
    cr_client.fetch_guild.assert_not_awaited()

    # Canonical collision after ClassicRank returns a guild matching an already-registered name.
    canonical_existing = make_guild_roster_watch_config(server_id=111, guild_names=("ChaneI",))
    cr_client.fetch_guild.return_value = _make_cr_guild(name="ChaneI")
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=canonical_existing)),
        pytest.raises(ServerConfigError) as canonical_dup_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="OldAlias", client=cr_client)
    assert canonical_dup_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED


async def test_prepare_register_watched_guild_404_returns_close_matches_and_handles_search_failures(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111))
    cr_client = _make_mock_cr_client()
    cr_client.fetch_guild.side_effect = ClassicRankError.not_found(name="Chanel", world="windia")
    cr_client.search_guild_matches.return_value = ClassicRankGuildSearchResult(
        world="windia",
        query="Chanel",
        close_matches=("ChaneI", "Channel", "Chanels", "Chanel2", "Chanel3", "ExtraSixth"),
    )

    with patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)):
        result = await prepare_register_watched_guild(ctx=ctx, raw_name="Chanel", client=cr_client)

    assert isinstance(result, NotFoundWatchedGuildRegistration)
    assert result.query_name == "Chanel"
    assert len(result.close_matches) == CLASSICRANK_GUILD_CLOSE_MATCHES_MAX
    assert result.close_matches == ("ChaneI", "Channel", "Chanels", "Chanel2", "Chanel3")
    cr_client.sleep_read_pace.assert_awaited_once()
    cr_client.search_guild_matches.assert_awaited_once_with(name="Chanel", world="windia")

    # Search failure degrades cleanly to empty suggestions (warning on transient error).
    cr_client.search_guild_matches.side_effect = ClassicRankError.upstream_unavailable(status_code=503)
    with (
        caplog.at_level(logging.WARNING, logger=service.__name__),
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
    ):
        degraded = await prepare_register_watched_guild(ctx=ctx, raw_name="Chanel", client=cr_client)
    assert degraded == NotFoundWatchedGuildRegistration(query_name="Chanel", close_matches=())
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)

    # Search auth failure logs at ERROR and still returns empty suggestions.
    caplog.clear()
    cr_client.search_guild_matches.side_effect = ClassicRankError.auth_failed(status_code=401)
    with (
        caplog.at_level(logging.ERROR, logger=service.__name__),
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
    ):
        auth_degraded = await prepare_register_watched_guild(ctx=ctx, raw_name="Chanel", client=cr_client)
    assert auth_degraded == NotFoundWatchedGuildRegistration(query_name="Chanel", close_matches=())
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


async def test_prepare_register_watched_guild_handles_api_errors_and_world_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111))
    cr_client = _make_mock_cr_client()

    # INVALID_NAME maps to ServerConfigError.
    cr_client.fetch_guild.side_effect = ClassicRankError.invalid_name(name="Bad", reason="bad_request")
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        pytest.raises(ServerConfigError) as invalid_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="Bad", client=cr_client)
    assert invalid_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_NAME_INVALID

    # AUTH_FAILED logs at ERROR and returns Unavailable.
    caplog.clear()
    cr_client.fetch_guild.side_effect = ClassicRankError.auth_failed(status_code=401, reason="unauthorized")
    with (
        caplog.at_level(logging.ERROR, logger=service.__name__),
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
    ):
        auth_result = await prepare_register_watched_guild(ctx=ctx, raw_name="ChaneI", client=cr_client)
    assert isinstance(auth_result, UnavailableWatchedGuildRegistration)
    assert auth_result.error_code is ClassicRankError.auth_failed(status_code=401).code
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)

    # RATE_LIMITED, UPSTREAM_UNAVAILABLE, INVALID_RESPONSE log at WARNING and return Unavailable.
    for api_err in (
        ClassicRankError.rate_limited(retry_after_seconds=5.0),
        ClassicRankError.upstream_unavailable(status_code=503),
        ClassicRankError.invalid_response(reason="bad_json"),
    ):
        caplog.clear()
        cr_client.fetch_guild.side_effect = api_err
        with (
            caplog.at_level(logging.WARNING, logger=service.__name__),
            patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        ):
            unavail = await prepare_register_watched_guild(ctx=ctx, raw_name="ChaneI", client=cr_client)
        assert isinstance(unavail, UnavailableWatchedGuildRegistration)
        assert unavail.error_code is api_err.code
        assert any(rec.levelno == logging.WARNING for rec in caplog.records)

    # World mismatch returns Unavailable(INVALID_RESPONSE).
    cr_client.fetch_guild.side_effect = None
    cr_client.fetch_guild.return_value = _make_cr_guild(name="ChaneI", world="zenith")
    with patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)):
        mismatch = await prepare_register_watched_guild(ctx=ctx, raw_name="ChaneI", client=cr_client)
    assert isinstance(mismatch, UnavailableWatchedGuildRegistration)
    assert mismatch.error_code is ClassicRankError.invalid_response().code

    # Invalid canonical guild name from an injected client returns Unavailable(INVALID_RESPONSE).
    cr_client.fetch_guild.return_value = _make_cr_guild(name="Bad/Name", world="windia")
    with patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)):
        invalid_name = await prepare_register_watched_guild(ctx=ctx, raw_name="ChaneI", client=cr_client)
    assert isinstance(invalid_name, UnavailableWatchedGuildRegistration)
    assert invalid_name.error_code is ClassicRankError.invalid_response().code

    # Whitespace-padded canonical guild name still trips the duplicate check after normalization.
    cr_client.fetch_guild.return_value = _make_cr_guild(name="  ChaneI  ", world="windia")
    existing = make_guild_roster_watch_config(server_id=111, guild_names=("ChaneI",))
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=existing)),
        pytest.raises(ServerConfigError) as padded_dup_exc,
    ):
        await prepare_register_watched_guild(ctx=ctx, raw_name="Alias", client=cr_client)
    assert padded_dup_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED


async def test_confirm_register_watched_guild_persists_canonical_name_and_maps_db_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    now = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111), curr_time=now)
    cr_guild = _make_cr_guild(name="ChaneI", display_name="Chanel")
    saved_row = make_watched_guild(server_id=111, guild_name="ChaneI")
    updated_config = make_guild_roster_watch_config(server_id=111, channel_id=777, guilds=[saved_row])
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()

    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        patch.object(
            service,
            "persist_register_watched_guild",
            new=AsyncMock(return_value=updated_config),
        ) as mock_persist,
    ):
        result = await confirm_register_watched_guild(ctx=ctx, guild=cr_guild, locks=locks)

    mock_persist.assert_awaited_once_with(server_id=111, guild=cr_guild, curr_time=now)
    assert result.config == updated_config
    assert result.registered_guild is saved_row
    assert result.registered_guild.guild_name == "ChaneI"
    assert len(locks) == 0

    # Non-windia world rejected.
    with pytest.raises(ValueError, match="windia"):
        await confirm_register_watched_guild(ctx=ctx, guild=_make_cr_guild(world="zenith"), locks=locks)

    # In-lock duplicate pre-check rejects before invoking persistence.
    existing_with_guild = make_guild_roster_watch_config(server_id=111, guild_names=("ChaneI",))
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=existing_with_guild)),
        patch.object(service, "persist_register_watched_guild", new=AsyncMock()) as mock_skip_persist,
        pytest.raises(ServerConfigError) as pre_dup_exc,
    ):
        await confirm_register_watched_guild(ctx=ctx, guild=cr_guild, locks=locks)
    assert pre_dup_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED
    mock_skip_persist.assert_not_awaited()

    # Reloaded config missing the newly registered guild raises RuntimeError.
    empty_reloaded = make_guild_roster_watch_config(server_id=111, channel_id=777, guilds=[])
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        patch.object(service, "persist_register_watched_guild", new=AsyncMock(return_value=empty_reloaded)),
        pytest.raises(RuntimeError, match="missing from reloaded config"),
    ):
        await confirm_register_watched_guild(ctx=ctx, guild=cr_guild, locks=locks)

    # DB-layer DuplicateRecordError and GuildRosterWatchCapacityError translate to ServerConfigError.
    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        patch.object(
            service,
            "persist_register_watched_guild",
            new=AsyncMock(side_effect=DuplicateRecordError("dup")),
        ),
        pytest.raises(ServerConfigError) as dup_exc,
    ):
        await confirm_register_watched_guild(ctx=ctx, guild=cr_guild, locks=locks)
    assert dup_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_GUILD_ALREADY_REGISTERED

    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
        patch.object(
            service,
            "persist_register_watched_guild",
            new=AsyncMock(
                side_effect=GuildRosterWatchCapacityError(
                    max_guilds=GUILD_ROSTER_WATCH_MAX_GUILDS,
                    current_count=GUILD_ROSTER_WATCH_MAX_GUILDS,
                    requested_count=1,
                )
            ),
        ),
        pytest.raises(ServerConfigError) as cap_exc,
    ):
        await confirm_register_watched_guild(ctx=ctx, guild=cr_guild, locks=locks)
    assert cap_exc.value.code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_TOO_MANY_GUILDS


async def test_confirm_register_watched_guild_serializes_concurrent_calls_under_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111), curr_time=datetime(2026, 12, 23, tzinfo=UTC))
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    state = {"guild_names": [f"Guild{i}" for i in range(GUILD_ROSTER_WATCH_MAX_GUILDS - 1)]}
    first_entered_persist = asyncio.Event()
    allow_first_persist_finish = asyncio.Event()

    async def _fake_get(*, server_id: int) -> object:
        return make_guild_roster_watch_config(server_id=server_id, guild_names=tuple(state["guild_names"]))

    async def _fake_persist(*, server_id: int, guild: ClassicRankGuild, curr_time: datetime) -> object:
        first_entered_persist.set()
        await allow_first_persist_finish.wait()
        state["guild_names"].append(guild.name)
        return make_guild_roster_watch_config(server_id=server_id, guild_names=tuple(state["guild_names"]))

    with (
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(side_effect=_fake_get)),
        patch.object(service, "persist_register_watched_guild", new=AsyncMock(side_effect=_fake_persist)),
    ):
        first_task = asyncio.create_task(
            confirm_register_watched_guild(ctx=ctx, guild=_make_cr_guild(name="Guild9"), locks=locks)
        )
        await first_entered_persist.wait()
        second_task = asyncio.create_task(
            confirm_register_watched_guild(ctx=ctx, guild=_make_cr_guild(name="Guild10"), locks=locks)
        )
        await asyncio.sleep(0)
        assert not second_task.done()
        allow_first_persist_finish.set()
        results = await asyncio.gather(first_task, second_task, return_exceptions=True)

    assert not isinstance(results[0], BaseException)
    assert isinstance(results[1], ServerConfigError)
    assert results[1].code is ServerConfigErrorCode.GUILD_ROSTER_WATCH_TOO_MANY_GUILDS
    assert len(locks) == 0


async def test_remove_reset_and_get_server_guild_roster_watch_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLASSICRANK_API_KEY", "crk_test")
    now = datetime(2026, 12, 23, 4, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, guild=_make_guild(guild_id=111), curr_time=now)
    removed_row = make_watched_guild(server_id=111, guild_name="ChaneI")
    remaining_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guilds=[])
    locks: KeyedAsyncLock[int] = KeyedAsyncLock()

    with (
        patch.object(service, "delete_watched_guild", new=AsyncMock(return_value=removed_row)) as mock_del_guild,
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=remaining_cfg)),
    ):
        removed = await remove_watched_guild(ctx=ctx, guild_name="ChaneI", locks=locks)
    assert removed.was_removed is True
    assert removed.removed_guild is removed_row
    assert removed.config is remaining_cfg
    assert resolve_guild_roster_watch_status(config=removed.config) is GuildRosterWatchConfigStatus.MISSING_GUILDS
    mock_del_guild.assert_awaited_once_with(
        server_id=111,
        guild_name="ChaneI",
        curr_time=now,
        world="windia",
    )

    with (
        patch.object(service, "delete_watched_guild", new=AsyncMock(return_value=None)),
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
    ):
        noop = await remove_watched_guild(ctx=ctx, guild_name="Missing", locks=locks)
    assert noop.was_removed is False
    assert noop.removed_guild is None
    assert noop.config is None

    # Legacy non-URL-path-safe guild names remain removable individually.
    with (
        patch.object(service, "delete_watched_guild", new=AsyncMock(return_value=None)) as mock_del_legacy,
        patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=None)),
    ):
        legacy_removed = await remove_watched_guild(ctx=ctx, guild_name="  Legacy/Name  ", locks=locks)
    assert legacy_removed.was_removed is False
    mock_del_legacy.assert_awaited_once_with(
        server_id=111,
        guild_name="Legacy/Name",
        curr_time=now,
        world="windia",
    )

    with patch.object(service, "get_guild_roster_watch_config", new=AsyncMock(return_value=remaining_cfg)) as mock_get:
        assert await get_server_guild_roster_watch_config(ctx=ctx) is remaining_cfg
    mock_get.assert_awaited_once_with(server_id=111)

    with patch.object(
        service,
        "delete_guild_roster_watch_config",
        new=AsyncMock(return_value=remaining_cfg),
    ) as mock_reset:
        assert await reset_guild_roster_watch_config(ctx=ctx, locks=locks) is remaining_cfg
    mock_reset.assert_awaited_once_with(server_id=111)
    assert len(locks) == 0
