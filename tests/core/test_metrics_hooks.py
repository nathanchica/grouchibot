import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import OperationalError

from core.bot import GrouchiBot
from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from core.metrics_hooks import MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH, RESTRICTED_REPLY_DELETE_AFTER_SECONDS
from data.common.errors import DatabaseUnavailableError
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
)
from services.errors import RestrictionVerificationError, TimeoutLookupError
from tests.factories import make_mock_context, make_mock_guild, make_mock_interaction
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from views.formatting import format_timeout_notice


async def test_on_command_error_handles_timeouts_db_errors_command_not_found_and_fallback(
    caplog: pytest.LogCaptureFixture,
):
    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()
    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = TimeoutRestriction(expires_at=expires_at)

    # UserRestrictedCheckFailure (timeout) -> non-pinging auto-deleting notice
    timeout_ctx = make_mock_context(guild=guild)
    await bot.on_command_error(timeout_ctx, UserRestrictedCheckFailure(restriction=timeout_restriction))
    timeout_ctx.reply.assert_awaited_once()
    assert timeout_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timeout_ctx.reply.await_args.kwargs["mention_author"] is False
    assert timeout_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # UserRestrictedCheckFailure (blocked role) -> generic non-pinging auto-deleting notice
    blocked_ctx = make_mock_context(guild=guild)
    await bot.on_command_error(blocked_ctx, UserRestrictedCheckFailure(restriction=BlockedRoleRestriction()))
    blocked_ctx.reply.assert_awaited_once()
    assert blocked_ctx.reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert blocked_ctx.reply.await_args.kwargs["mention_author"] is False
    assert blocked_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # DatabaseUnavailableCheckFailure / RestrictionVerificationCheckFailure -> generic error without extra traceback log
    for cmd_err in (
        DatabaseUnavailableCheckFailure("down"),
        RestrictionVerificationCheckFailure("fetch failed"),
    ):
        err_ctx = make_mock_context(guild=guild)
        with caplog.at_level(logging.ERROR, logger="grouchibot"):
            await bot.on_command_error(err_ctx, cmd_err)
        assert err_ctx.reply.await_args.args == (GENERIC_ERROR,)
        assert caplog.records == []

    # Wrapped DB error -> logs exception and replies generic error
    cmd_ctx = make_mock_context(guild=guild)
    cmd_ctx.command = MagicMock(qualified_name="config show")
    invoke_err = commands.CommandInvokeError(OperationalError("SELECT 1", {}, Exception("unreachable")))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.on_command_error(cmd_ctx, invoke_err)
    assert cmd_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert any("Database error during command config show in server 111" in rec.message for rec in caplog.records)

    # CommandNotFound with blank or non-str invoked_with -> silent
    for blank_val in ("", "   ", None):
        blank_ctx = make_mock_context(guild=guild, invoked_with=blank_val)
        await bot.on_command_error(blank_ctx, commands.CommandNotFound("blank"))
        blank_ctx.reply.assert_not_awaited()

    # CommandNotFound for timed-out or role-blocked user -> restriction reply instead of unknown command
    timed_out_nf_ctx = make_mock_context(guild=guild, invoked_with="unknowncmd")
    with patch(
        "core.metrics_hooks.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)
    ) as mock_nf_check:
        await bot.on_command_error(timed_out_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert mock_nf_check.await_args is not None
    assert mock_nf_check.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS
    assert timed_out_nf_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timed_out_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    blocked_nf_ctx = make_mock_context(guild=guild, invoked_with="unknowncmd")
    with patch("core.metrics_hooks.check_user_restriction", new=AsyncMock(return_value=BlockedRoleRestriction())):
        await bot.on_command_error(blocked_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert blocked_nf_ctx.reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert blocked_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # CommandNotFound when restriction lookup / member verification fails -> fails closed with GENERIC_ERROR
    for lookup_err in (TimeoutLookupError("db err"), RestrictionVerificationError("fetch failed")):
        err_nf_ctx = make_mock_context(guild=guild, invoked_with="unknowncmd")
        with patch("core.metrics_hooks.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            await bot.on_command_error(err_nf_ctx, commands.CommandNotFound("unknowncmd"))
        assert err_nf_ctx.reply.await_args.args == (GENERIC_ERROR,)

    # CommandNotFound when unrestricted -> escapes & truncates command name
    long_cmd = "a" * (MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH + 10)
    for raw_cmd, expected_display in (
        ("  @everyone  ", "@\u200beveryone"),
        (long_cmd, f"{'a' * MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH}..."),
    ):
        nf_ctx = make_mock_context(guild=guild, invoked_with=raw_cmd)
        with patch("core.metrics_hooks.check_user_restriction", new=AsyncMock(return_value=None)):
            await bot.on_command_error(nf_ctx, commands.CommandNotFound(raw_cmd))
        assert nf_ctx.reply.await_args.args == (f'No command called "{expected_display}" found.',)
        assert nf_ctx.reply.await_args.kwargs["mention_author"] is False

    # CommandNotFound in DM skips restriction lookup and replies directly
    dm_nf_ctx = make_mock_context(guild=None, invoked_with="test")
    with patch("core.metrics_hooks.check_user_restriction", new=AsyncMock()) as mock_check:
        await bot.on_command_error(dm_nf_ctx, commands.CommandNotFound("test"))
    mock_check.assert_not_awaited()
    assert dm_nf_ctx.reply.await_args.args == ('No command called "test" found.',)

    # Other CommandError delegates to super().on_command_error
    other_ctx = make_mock_context(guild=guild)
    other_err = commands.CheckFailure("other")
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super:
        await bot.on_command_error(other_ctx, other_err)
    mock_super.assert_awaited_once_with(other_ctx, other_err)


async def test_bot_records_slash_mention_and_autocomplete_metrics():
    from data.metrics.constants import MetricActorType, MetricOutcome, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from handlers.common import mark_command_error_outcome, set_command_metric_outcome
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    bot = GrouchiBot(connect_db=False)
    guild = make_mock_guild()
    cmd = MagicMock(spec=app_commands.Command)
    cmd.qualified_name = "fame raise"

    # Admin vs regular user classification on slash completion
    admin_interaction = make_mock_interaction(bot=bot, guild=guild, user_id=101, command=cmd)
    admin_interaction.user.bot = False
    admin_interaction.user.roles = []
    admin_interaction.user.guild_permissions = discord.Permissions(moderate_members=True)
    assert await _run_slash_with_timing(bot=bot, interaction=admin_interaction, command=cmd) is True

    reg_interaction = make_mock_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    reg_interaction.user.bot = False
    reg_interaction.user.roles = []
    reg_interaction.user.guild_permissions = discord.Permissions.none()
    await bot.on_app_command_completion(reg_interaction, cmd)

    # Caught handler rejection & caught DB error on slash commands
    rejected_interaction = make_mock_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    rejected_interaction.user.bot = False
    rejected_interaction.user.roles = []
    rejected_interaction.user.guild_permissions = discord.Permissions.none()
    set_command_metric_outcome(target=rejected_interaction, outcome=MetricOutcome.REJECTED)
    assert await _run_slash_with_timing(bot=bot, interaction=rejected_interaction, command=cmd) is True

    db_err_interaction = make_mock_interaction(bot=bot, guild=guild, user_id=303, command=cmd)
    db_err_interaction.user.bot = False
    db_err_interaction.user.roles = []
    db_err_interaction.user.guild_permissions = discord.Permissions.none()
    mark_command_error_outcome(target=db_err_interaction, exc=OperationalError("stmt", {}, Exception("down")))
    assert await _run_slash_with_timing(bot=bot, interaction=db_err_interaction, command=cmd) is True

    # Autocomplete ok (executed end-to-end through tree._call)
    from cogs.party import PartyCog

    await bot.add_cog(PartyCog(bot))
    ac_interaction = make_mock_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_interaction.extras = {}
    ac_interaction.user.roles = []
    ac_interaction.user.guild_permissions = discord.Permissions.none()
    ac_interaction.response.autocomplete = AsyncMock(
        side_effect=lambda *_args, **_kwargs: setattr(ac_interaction.response.is_done, "return_value", True)
    )
    ac_interaction.data = {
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
    with (
        patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("handlers.party.slash.load_party_autocomplete_candidates", new=AsyncMock(return_value=[])),
    ):
        await bot.tree._call(ac_interaction)
        assert ac_interaction.command_failed is False

    # Autocomplete DB error inside handler -> records .db_error (not .ok)
    ac_db_err_interaction = make_mock_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_db_err_interaction.extras = {}
    ac_db_err_interaction.user.roles = []
    ac_db_err_interaction.user.guild_permissions = discord.Permissions.none()
    ac_db_err_interaction.response.autocomplete = AsyncMock(
        side_effect=lambda *_args, **_kwargs: setattr(ac_db_err_interaction.response.is_done, "return_value", True)
    )
    ac_db_err_interaction.data = {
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
    with (
        patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "handlers.party.slash.load_party_autocomplete_candidates",
            new=AsyncMock(side_effect=OperationalError("stmt", {}, Exception("down"))),
        ),
    ):
        await bot.tree._call(ac_db_err_interaction)

    # Autocomplete uncaught exception inside callback -> records .error (not .ok)
    ac_uncaught_interaction = make_mock_interaction(
        bot=bot,
        guild=guild,
        guild_id=guild.id,
        user_id=202,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_uncaught_interaction.extras = {}
    ac_uncaught_interaction.user.roles = []
    ac_uncaught_interaction.user.guild_permissions = discord.Permissions.none()
    ac_uncaught_interaction.data = {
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
    with (
        patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "cogs.party.handle_slash_party_alias_autocomplete",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await bot.tree._call(ac_uncaught_interaction)

    # TransformerError and NoPrivateMessage in tree.on_error record REJECTED (not ERROR)
    transformer_ix = make_mock_interaction(bot=bot, guild=guild, user_id=202, command=cmd)
    transformer_ix.user.bot = False
    transformer_ix.user.roles = []
    transformer_ix.user.guild_permissions = discord.Permissions.none()
    with patch("discord.app_commands.CommandTree.on_error", new=AsyncMock()):
        await bot.tree.on_error(
            transformer_ix,
            app_commands.TransformerError(
                "bad",
                discord.AppCommandOptionType.user,
                MagicMock(_error_display_name="Member"),
            ),
        )
        await bot.tree.on_error(
            make_mock_interaction(bot=bot, guild=None, user_id=202, command=cmd),
            app_commands.NoPrivateMessage(),
        )

    # Mention completion (.ok and .rejected), UserInputError (.rejected), CommandNotFound DB error, and unknown command
    ctx = make_mock_context(guild=guild, author_id=202)
    ctx.author.bot = False
    ctx.author.roles = []
    ctx.author.guild_permissions = discord.Permissions.none()
    ctx.command = MagicMock(qualified_name="help")
    await bot.on_command_completion(ctx)

    rejected_ctx = make_mock_context(guild=guild, author_id=202)
    rejected_ctx.author.bot = False
    rejected_ctx.author.roles = []
    rejected_ctx.author.guild_permissions = discord.Permissions.none()
    rejected_ctx.command = MagicMock(qualified_name="fame")
    set_command_metric_outcome(target=rejected_ctx, outcome=MetricOutcome.REJECTED)
    await bot.on_command_completion(rejected_ctx)

    user_input_ctx = make_mock_context(guild=guild, author_id=202)
    user_input_ctx.author.bot = False
    user_input_ctx.author.roles = []
    user_input_ctx.author.guild_permissions = discord.Permissions.none()
    user_input_ctx.command = MagicMock(qualified_name="fame")
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()):
        await bot.on_command_error(user_input_ctx, commands.UserInputError("bad arg"))

    unknown_db_ctx = make_mock_context(guild=guild, author_id=202, invoked_with="badcmd")
    unknown_db_ctx.author.roles = []
    unknown_db_ctx.author.guild_permissions = discord.Permissions.none()
    with patch(
        "core.metrics_hooks.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))
    ):
        await bot.on_command_error(unknown_db_ctx, commands.CommandNotFound())

    unknown_ctx = make_mock_context(guild=guild, author_id=202, invoked_with="badcmd")
    unknown_ctx.author.roles = []
    unknown_ctx.author.guild_permissions = discord.Permissions.none()
    with patch("core.metrics_hooks.check_user_restriction", new=AsyncMock(return_value=None)):
        await bot.on_command_error(unknown_ctx, commands.CommandNotFound())

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, actors, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[("cmd.slash.fame.raise.ok", MetricUserType.ADMIN)] == 1
    assert counter_map[("cmd.slash.fame.raise.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.slash.fame.raise.rejected", MetricUserType.REGULAR)] == 2
    assert counter_map[("cmd.slash.fame.raise.rejected", MetricUserType.UNKNOWN)] == 1
    assert counter_map[("cmd.slash.fame.raise.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.autocomplete.party.join.error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.help.ok", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.fame.rejected", MetricUserType.REGULAR)] == 2
    assert counter_map[("cmd.mention.unknown.db_error", MetricUserType.REGULAR)] == 1
    assert counter_map[("cmd.mention.unknown.not_found", MetricUserType.REGULAR)] == 1
    # Latency is recorded only on .ok completions (admin slash .ok only here, not rejected/db_error)
    assert any(k.startswith("latency.cmd_slash.") and ut is MetricUserType.ADMIN for k, ut in counter_map)
    assert not any(k.startswith("latency.cmd_slash.") and ut is MetricUserType.REGULAR for k, ut in counter_map)

    # DB error user 303 is excluded from DAU actors
    actor_map = {a.user_id: a.user_type for a in actors}
    assert actor_map == {101: MetricActorType.ADMIN, 202: MetricActorType.REGULAR}


async def _run_slash_with_timing(
    *,
    bot: GrouchiBot,
    interaction: MagicMock,
    command: MagicMock,
) -> bool:
    with patch("core.command_tree.check_user_restriction", new=AsyncMock(return_value=None)):
        allowed = await bot.tree.interaction_check(interaction)
    await bot.on_app_command_completion(interaction, command)
    return allowed


async def test_bot_cold_cache_classifies_custom_admin_after_restriction_check_and_awaits_background_tasks():
    from data.metrics.constants import MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from data.server_config.cache import clear_server_config_cache, get_cached_server_config
    from data.server_config.models import ServerConfig, ServerConfigRole
    from domain.server_config.constants import EmbedColor, ServerConfigRoleType
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    custom_cfg = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.AQUA,
        roles=[ServerConfigRole(server_id=111, role_id=777, role_type=ServerConfigRoleType.ADMIN)],
    )

    async def _populate_cache_and_return(*args, **kwargs):
        del args, kwargs
        with patch("data.server_config.cache.run_read", new=AsyncMock(return_value=custom_cfg)):
            await get_cached_server_config(server_id=111)
        return None

    clear_server_config_cache()
    try:
        bot = GrouchiBot(connect_db=False)
        guild = make_mock_guild(guild_id=111)

        # Member holds custom admin role 777, but lacks Discord moderate_members permission.
        from cogs.party import PartyCog

        await bot.add_cog(PartyCog(bot))
        ac_interaction = make_mock_interaction(
            bot=bot,
            guild=guild,
            guild_id=guild.id,
            user_id=303,
            interaction_type=discord.InteractionType.autocomplete,
        )
        ac_interaction.extras = {}
        ac_interaction.user.roles = [MagicMock(id=777)]
        ac_interaction.user.guild_permissions = discord.Permissions.none()
        ac_interaction.response.autocomplete = AsyncMock(
            side_effect=lambda *_args, **_kwargs: setattr(ac_interaction.response.is_done, "return_value", True)
        )
        ac_interaction.data = {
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

        with (
            patch("core.command_tree.check_user_restriction", side_effect=_populate_cache_and_return),
            patch("handlers.party.slash.load_party_autocomplete_candidates", new=AsyncMock(return_value=[])),
        ):
            await bot.tree._call(ac_interaction)
            assert ac_interaction.command_failed is False

        clear_server_config_cache()

        unknown_ctx = make_mock_context(guild=guild, author_id=303, invoked_with="badcmd")
        unknown_ctx.author.roles = [MagicMock(id=777)]
        unknown_ctx.author.guild_permissions = discord.Permissions.none()
        with patch("core.metrics_hooks.check_user_restriction", side_effect=_populate_cache_and_return):
            await bot.on_command_error(unknown_ctx, commands.CommandNotFound())

        await collector.flush_once()
        assert flush_mock.await_args is not None
        counters, _, _ = flush_mock.await_args.args
        counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
        assert counter_map[("cmd.autocomplete.party.join.ok", MetricUserType.ADMIN)] == 1
        assert counter_map[("cmd.mention.unknown.not_found", MetricUserType.ADMIN)] == 1

        # GrouchiBot.close() cancels and awaits pending _background_tasks cleanly.
        cancelled_observed = False

        async def _pending_bg():
            nonlocal cancelled_observed
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_observed = True
                raise

        bg_task = asyncio.create_task(_pending_bg())
        await asyncio.sleep(0)
        bot._background_tasks.add(bg_task)
        await bot.close()
        assert cancelled_observed is True
        assert bg_task.done()
        assert len(bot._background_tasks) == 0
    finally:
        clear_server_config_cache()
