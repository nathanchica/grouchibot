import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest
from discord import app_commands
from sqlalchemy.exc import OperationalError

from core.bot import GrouchiBot
from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from services.common import (
    AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS,
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
)
from services.errors import (
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from tests.factories import make_mock_guild, make_mock_interaction, make_timeout
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from views.common import format_timeout_notice


async def test_command_tree_interaction_check_allows_blocks_and_handles_autocomplete():
    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()
    active_timeout = make_timeout()
    timeout_restriction = TimeoutRestriction(expires_at=active_timeout.expires_at)
    blocked_restriction = BlockedRoleRestriction()

    # Allowed when unrestricted
    app_interaction = make_mock_interaction(bot=bot, guild=guild, user_id=222)
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot.tree.interaction_check(app_interaction) is True
    mock_check.assert_awaited_once_with(guild_id=111, user=app_interaction.user, guild=guild)

    # Uncached guild falls back to guild_id; DM passes guild_id=None
    dm_interaction = make_mock_interaction(bot=bot, guild=None, guild_id=None, user_id=222)
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot.tree.interaction_check(dm_interaction) is True
    mock_check.assert_awaited_once_with(guild_id=None, user=dm_interaction.user, guild=None)

    # Timed out application command raises UserRestrictedCheckFailure
    uncached_interaction = make_mock_interaction(bot=bot, guild=None, guild_id=333, user_id=222)
    with (
        patch(
            "core.command_tree.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)
        ) as mock_check,
        pytest.raises(UserRestrictedCheckFailure) as exc_info,
    ):
        await bot.tree.interaction_check(uncached_interaction)
    assert exc_info.value.restriction == timeout_restriction
    mock_check.assert_awaited_once_with(guild_id=333, user=uncached_interaction.user, guild=None)

    # Blocked role application command raises UserRestrictedCheckFailure
    with (
        patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedCheckFailure) as blocked_exc,
    ):
        await bot.tree.interaction_check(app_interaction)
    assert blocked_exc.value.restriction == blocked_restriction

    # Restricted autocomplete responds with empty list and returns False (swallowing HTTPException)
    ac_interaction = make_mock_interaction(
        bot=bot,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    for restriction in (timeout_restriction, blocked_restriction):
        ac_interaction.response.autocomplete.reset_mock()
        with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=restriction)):
            assert await bot.tree.interaction_check(ac_interaction) is False
        ac_interaction.response.autocomplete.assert_awaited_once_with([])

    ac_interaction.response.autocomplete = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=400), "expired")
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)):
        assert await bot.tree.interaction_check(ac_interaction) is False

    # Lookup / verification error fails closed: DatabaseUnavailableCheckFailure or RestrictionVerificationCheckFailure
    # for commands, empty list for autocomplete
    for lookup_err, expected_exc in (
        (TimeoutLookupError("db down"), DatabaseUnavailableCheckFailure),
        (ServerConfigLookupError("cfg down"), DatabaseUnavailableCheckFailure),
        (RestrictionVerificationError("fetch failed"), RestrictionVerificationCheckFailure),
    ):
        with (
            patch("core.command_tree.check_user_restriction", new=AsyncMock(side_effect=lookup_err)),
            pytest.raises(expected_exc),
        ):
            await bot.tree.interaction_check(app_interaction)

        ac_err_interaction = make_mock_interaction(
            bot=bot,
            guild=guild,
            interaction_type=discord.InteractionType.autocomplete,
        )
        with patch("core.command_tree.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            assert await bot.tree.interaction_check(ac_err_interaction) is False
        ac_err_interaction.response.autocomplete.assert_awaited_once_with([])


async def test_command_tree_on_error_routes_restrictions_db_errors_and_other_errors(caplog: pytest.LogCaptureFixture):
    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()
    expires_at = datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)
    timeout_restriction = TimeoutRestriction(expires_at=expires_at)

    # Timeout error before response.is_done() -> ephemeral response
    interaction = make_mock_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(interaction, UserRestrictedCheckFailure(restriction=timeout_restriction))
    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Blocked role error before response.is_done() -> generic ephemeral denial
    blocked_interaction = make_mock_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(blocked_interaction, UserRestrictedCheckFailure(restriction=BlockedRoleRestriction()))
    blocked_interaction.response.send_message.assert_awaited_once_with(
        BOT_ACCESS_DENIED_ERROR,
        ephemeral=True,
    )

    # Timeout error after response.is_done() -> followup
    done_interaction = make_mock_interaction(bot=bot, guild=guild, response_done=True)
    await bot.tree.on_error(done_interaction, UserRestrictedCheckFailure(restriction=timeout_restriction))
    done_interaction.followup.send.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # DatabaseUnavailable or RestrictionVerification check failure -> generic ephemeral error without traceback log
    for app_err in (
        DatabaseUnavailableCheckFailure("lookup failed"),
        RestrictionVerificationCheckFailure("member fetch failed"),
    ):
        err_interaction = make_mock_interaction(bot=bot, guild=guild)
        with caplog.at_level(logging.ERROR, logger="grouchibot"):
            await bot.tree.on_error(err_interaction, app_err)
        err_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        assert caplog.records == []

    # Wrapped DB error -> logs exception + generic ephemeral error
    cmd = MagicMock(spec=app_commands.Command)
    cmd.name = "check"
    cmd.qualified_name = "fame check"
    invoke_interaction = make_mock_interaction(bot=bot, guild=guild, command=cmd, response_done=True)
    invoke_err = app_commands.CommandInvokeError(cmd, OperationalError("SELECT 1", {}, Exception("unreachable")))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.tree.on_error(invoke_interaction, invoke_err)
    invoke_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert any("Database error during app command 'fame check' in server 111" in rec.message for rec in caplog.records)

    # Other app errors delegate to super().on_error
    other_interaction = make_mock_interaction(bot=bot, guild=guild)
    other_err = app_commands.CheckFailure("other")
    with patch.object(app_commands.CommandTree, "on_error", new=AsyncMock()) as mock_super:
        await bot.tree.on_error(other_interaction, other_err)
    mock_super.assert_awaited_once_with(other_interaction, other_err)


async def test_tree_on_error_records_autocomplete_metrics_without_double_counting():
    from data.metrics.constants import MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()

    def _make_ac_ix() -> MagicMock:
        ix = make_mock_interaction(
            bot=bot,
            guild=guild,
            guild_id=guild.id,
            user_id=202,
            interaction_type=discord.InteractionType.autocomplete,
        )
        ix.extras = {}
        ix.user.roles = []
        ix.user.guild_permissions = discord.Permissions.none()
        ix.response.autocomplete = AsyncMock(
            side_effect=lambda *_args, **_kwargs: setattr(ix.response.is_done, "return_value", True)
        )
        ix.data = {
            "name": "party",
            "type": 1,
            "options": [
                {
                    "name": "join",
                    "type": 1,
                    "options": [{"name": "alias", "type": 3, "value": "k", "focused": True}],
                }
            ],
        }
        return ix

    # 1. UserRestrictedCheckFailure on autocomplete -> cmd.autocomplete.party.join.restricted + empty autocomplete
    restricted_ix = _make_ac_ix()
    await bot.tree.on_error(restricted_ix, UserRestrictedCheckFailure(restriction=BlockedRoleRestriction()))
    restricted_ix.response.autocomplete.assert_awaited_once_with([])
    restricted_ix.response.send_message.assert_not_awaited()

    # 2. Database error on autocomplete -> cmd.autocomplete.party.join.db_error
    db_ix = _make_ac_ix()
    await bot.tree.on_error(
        db_ix,
        app_commands.CommandInvokeError(MagicMock(), OperationalError("stmt", {}, Exception("down"))),
    )
    db_ix.response.autocomplete.assert_awaited_once_with([])
    db_ix.response.send_message.assert_not_awaited()

    # 3. Generic AppCommandError via _call -> _dispatch_error -> on_error records .error once (never cmd.slash.*)
    err_ix = _make_ac_ix()
    with (
        patch.object(
            app_commands.CommandTree,
            "_call",
            new=AsyncMock(side_effect=app_commands.AppCommandError("ac failed")),
        ),
        patch("discord.app_commands.CommandTree.on_error", new=AsyncMock()),
    ):
        try:
            await bot.tree._call(err_ix)
        except app_commands.AppCommandError as exc:
            await bot.tree._dispatch_error(err_ix, exc)
            # Duplicate on_error call for same interaction stays deduplicated
            await bot.tree.on_error(err_ix, exc)
    err_ix.response.autocomplete.assert_awaited_once_with([])
    err_ix.response.send_message.assert_not_awaited()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[("cmd.autocomplete.party.join.restricted", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.error", MetricUserType.REGULAR)] == 1
    assert not any(k.startswith("cmd.slash.") for k, _ in counter_map)


def _make_policy_interaction(
    *,
    bot: GrouchiBot,
    policy: object,
    guild: MagicMock | None = None,
    channel_id: int | None = None,
    data: dict[str, object] | None = None,
    interaction_type: discord.InteractionType = discord.InteractionType.application_command,
) -> MagicMock:
    from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY

    cmd = MagicMock(spec=app_commands.Command)
    cmd.qualified_name = "test cmd"
    cmd.extras = {SLASH_DEFER_POLICY_EXTRA_KEY: policy} if policy is not None else {}
    ix = make_mock_interaction(
        bot=bot,
        guild=guild or make_mock_guild(),
        guild_id=111,
        user_id=222,
        interaction_type=interaction_type,
        command=cmd,
    )
    ix.channel = None
    ix.channel_id = channel_id
    ix.extras = {}
    ix.data = data or {"name": "test", "type": 1, "options": []}
    ix.response.defer = AsyncMock(side_effect=lambda **_k: ix.response.is_done.configure_mock(return_value=True))
    ix.edit_original_response = AsyncMock()
    ix.delete_original_response = AsyncMock()
    return ix


async def test_command_tree_interaction_check_early_defer_policies_and_deferred_on_error(
    caplog: pytest.LogCaptureFixture,
):
    from utils.interactions import DeferredNoticeMode, SlashDeferPolicy, get_interaction_deferred_mode

    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()

    # 1. PUBLIC defers before check_user_restriction, and on_error deletes placeholder + sends ephemeral followup
    events: list[str] = []
    pub_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC, guild=guild)
    pub_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (events.append("defer"), pub_ix.response.is_done.configure_mock(return_value=True))
    )

    async def _restrict_restricted(**_k):
        events.append("restrict")
        return BlockedRoleRestriction()

    with (
        patch("core.command_tree.check_user_restriction", side_effect=_restrict_restricted),
        pytest.raises(UserRestrictedCheckFailure) as err_info,
    ):
        await bot.tree.interaction_check(pub_ix)
    assert events == ["defer", "restrict"]
    pub_ix.response.defer.assert_awaited_once_with()
    assert get_interaction_deferred_mode(interaction=pub_ix) is DeferredNoticeMode.PUBLIC_THINKING
    await bot.tree.on_error(pub_ix, err_info.value)
    pub_ix.delete_original_response.assert_awaited_once_with()
    pub_ix.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

    # 2. EPHEMERAL defers ephemerally before check_user_restriction, and on_error edits deferred ephemeral response
    eph_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.EPHEMERAL, guild=guild)
    with (
        patch("core.command_tree.check_user_restriction", new=AsyncMock(side_effect=TimeoutLookupError("db down"))),
        pytest.raises(DatabaseUnavailableCheckFailure) as db_err_info,
    ):
        await bot.tree.interaction_check(eph_ix)
    eph_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert get_interaction_deferred_mode(interaction=eph_ix) is DeferredNoticeMode.EPHEMERAL_THINKING
    await bot.tree.on_error(eph_ix, db_err_info.value)
    eph_ix.delete_original_response.assert_not_awaited()
    eph_ix.edit_original_response.assert_awaited_once()
    assert eph_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # 3. EPHEMERAL_UNLESS_PUBLIC branches on `public` option
    avail_priv_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        guild=guild,
        data={"name": "availability", "type": 1, "options": [{"name": "view", "type": 1, "options": []}]},
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
        assert await bot.tree.interaction_check(avail_priv_ix) is True
    avail_priv_ix.response.defer.assert_awaited_once_with(ephemeral=True)

    avail_pub_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC,
        guild=guild,
        data={
            "name": "availability",
            "type": 1,
            "options": [{"name": "view", "type": 1, "options": [{"name": "public", "type": 5, "value": True}]}],
        },
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
        assert await bot.tree.interaction_check(avail_pub_ix) is True
    avail_pub_ix.response.defer.assert_awaited_once_with()

    # 4. PUBLIC_IF_USER branches on `user` option
    add_modal_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PUBLIC_IF_USER,
        guild=guild,
        data={"name": "party", "type": 1, "options": [{"name": "add", "type": 1, "options": []}]},
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(add_modal_ix) is True
    add_modal_ix.response.defer.assert_not_awaited()
    assert mock_chk.await_args is not None
    assert "timeout" not in mock_chk.await_args.kwargs

    add_direct_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PUBLIC_IF_USER,
        guild=guild,
        data={
            "name": "party",
            "type": 1,
            "options": [{"name": "add", "type": 1, "options": [{"name": "user", "type": 6, "value": "333"}]}],
        },
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(add_direct_ix) is True
    add_direct_ix.response.defer.assert_awaited_once_with()
    assert mock_chk.await_args is not None
    assert mock_chk.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    # 5. EPHEMERAL_IF_USER branches on `user` option
    eph_modal_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.EPHEMERAL_IF_USER,
        guild=guild,
        data={
            "name": "rotation",
            "type": 1,
            "options": [{"name": "member", "type": 2, "options": [{"name": "add", "type": 1, "options": []}]}],
        },
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(eph_modal_ix) is True
    eph_modal_ix.response.defer.assert_not_awaited()
    assert mock_chk.await_args is not None
    assert "timeout" not in mock_chk.await_args.kwargs

    eph_direct_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.EPHEMERAL_IF_USER,
        guild=guild,
        data={
            "name": "rotation",
            "type": 1,
            "options": [
                {
                    "name": "member",
                    "type": 2,
                    "options": [{"name": "add", "type": 1, "options": [{"name": "user", "type": 6, "value": "333"}]}],
                }
            ],
        },
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(eph_direct_ix) is True
    eph_direct_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert get_interaction_deferred_mode(interaction=eph_direct_ix) is DeferredNoticeMode.EPHEMERAL_THINKING
    assert mock_chk.await_args is not None
    assert mock_chk.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    # 5. Autocomplete runs restriction check with bounded timeout and warning logging on cold timeout
    ac_ix = _make_policy_interaction(
        bot=bot,
        policy=SlashDeferPolicy.PUBLIC,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)) as mock_chk:
        assert await bot.tree.interaction_check(ac_ix) is True
    mock_chk.assert_awaited_once_with(
        guild_id=111,
        user=ac_ix.user,
        guild=guild,
        timeout=AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS,
        log_timeout_as_warning=True,
    )

    # 6. Failed defer logs warning and returns False cleanly without invoking DB check
    fail_defer_ix = _make_policy_interaction(bot=bot, policy=SlashDeferPolicy.PUBLIC, guild=guild)
    fail_defer_ix.response.defer = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=404, reason="Unknown Interaction"), "expired")
    )
    with (
        caplog.at_level(logging.WARNING, logger="grouchibot"),
        patch("core.command_tree.check_user_restriction", new=AsyncMock()) as mock_chk,
    ):
        assert await bot.tree.interaction_check(fail_defer_ix) is False
    mock_chk.assert_not_awaited()
    assert any("Failed to defer app command" in rec.message for rec in caplog.records)


async def test_command_tree_rotation_channel_defer_policies_use_cache_with_zero_db_calls():
    from data.party.constants import PartyKind
    from data.rotation.cache import (
        clear_rotation_channel_cache,
        load_rotation_channel_cache,
        put_cached_channel_binding,
    )
    from data.rotation.constants import RotationStatus
    from data.rotation.types import CachedChannelBinding
    from utils.interactions import DeferredNoticeMode, SlashDeferPolicy, get_interaction_deferred_mode

    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild(guild_id=111)

    clear_rotation_channel_cache()
    try:
        # Unloaded cache -> both bound and running rotation policies defer ephemerally.
        for policy in (SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION, SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION):
            unloaded_ix = _make_policy_interaction(bot=bot, policy=policy, guild=guild, channel_id=501)
            with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
                assert await bot.tree.interaction_check(unloaded_ix) is True
            unloaded_ix.response.defer.assert_awaited_once_with(ephemeral=True)
            assert get_interaction_deferred_mode(interaction=unloaded_ix) is DeferredNoticeMode.EPHEMERAL_THINKING

        # Preload empty authoritative cache, then populate standard party, stopped rotation, and running rotation.
        with patch("data.rotation.cache.run_read", new=AsyncMock(return_value=[])):
            await load_rotation_channel_cache()

        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=500,
                party_id=uuid4(),
                party_kind=PartyKind.STANDARD,
                alias="std",
                rotation_status=None,
            )
        )
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=501,
                party_id=uuid4(),
                party_kind=PartyKind.ROTATION,
                alias="stopped",
                rotation_status=RotationStatus.STOPPED,
            )
        )
        put_cached_channel_binding(
            binding=CachedChannelBinding(
                server_id=111,
                channel_id=502,
                party_id=uuid4(),
                party_kind=PartyKind.ROTATION,
                alias="running",
                rotation_status=RotationStatus.RUNNING,
            )
        )

        # Standard party or unbound channel or missing channel_id -> ephemeral for both policies.
        for cid in (500, 999, None):
            for policy in (SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION, SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION):
                ix = _make_policy_interaction(bot=bot, policy=policy, guild=guild, channel_id=cid)
                with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
                    assert await bot.tree.interaction_check(ix) is True
                ix.response.defer.assert_awaited_once_with(ephemeral=True)
                assert get_interaction_deferred_mode(interaction=ix) is DeferredNoticeMode.EPHEMERAL_THINKING

        # Stopped rotation -> PUBLIC_IN_BOUND_ROTATION defers publicly, PUBLIC_IN_RUNNING_ROTATION defers ephemerally.
        stopped_bound_ix = _make_policy_interaction(
            bot=bot,
            policy=SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION,
            guild=guild,
            channel_id=501,
        )
        with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
            assert await bot.tree.interaction_check(stopped_bound_ix) is True
        stopped_bound_ix.response.defer.assert_awaited_once_with()
        assert get_interaction_deferred_mode(interaction=stopped_bound_ix) is DeferredNoticeMode.PUBLIC_THINKING

        stopped_running_ix = _make_policy_interaction(
            bot=bot,
            policy=SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION,
            guild=guild,
            channel_id=501,
        )
        with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
            assert await bot.tree.interaction_check(stopped_running_ix) is True
        stopped_running_ix.response.defer.assert_awaited_once_with(ephemeral=True)
        assert get_interaction_deferred_mode(interaction=stopped_running_ix) is DeferredNoticeMode.EPHEMERAL_THINKING

        # Running rotation -> both policies defer publicly.
        for policy in (SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION, SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION):
            running_ix = _make_policy_interaction(bot=bot, policy=policy, guild=guild, channel_id=502)
            with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
                assert await bot.tree.interaction_check(running_ix) is True
            running_ix.response.defer.assert_awaited_once_with()
            assert get_interaction_deferred_mode(interaction=running_ix) is DeferredNoticeMode.PUBLIC_THINKING
    finally:
        clear_rotation_channel_cache()
