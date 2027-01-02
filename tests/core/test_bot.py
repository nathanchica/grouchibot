import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import OperationalError

from cogs.help import HelpCog
from cogs.server_config import ServerConfigCog
from core.bot import COMMAND_EDIT_MAX_AGE, GrouchiBot
from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from core.command_tree import GrouchiCommandTree
from core.metrics_hooks import RESTRICTED_REPLY_DELETE_AFTER_SECONDS
from data.common.errors import DatabaseUnavailableError
from handlers.common import mark_mention_command_succeeded
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
)
from services.errors import RestrictionVerificationError, ServerConfigLookupError, TimeoutLookupError
from tests.factories import (
    make_mock_context,
    make_mock_guild,
    make_server_config,
    make_timeout,
)
from utils.constants import BOT_ACCESS_DENIED_ERROR
from utils.idempotency import IdempotencyGuard
from views.formatting import format_timeout_notice


def test_grouchibot_initialization_configures_tree_and_global_check():
    bot = GrouchiBot(connect_db=False)

    assert isinstance(bot.tree, GrouchiCommandTree)
    assert bot.help_command is None
    assert bot.strip_after_prefix is True
    assert bot.case_insensitive is True
    assert bot.intents.members is True
    assert bot.intents.guilds is True
    assert bot.intents.message_content is True
    assert bot.connect_db is False
    assert bot.enable_error_alerts is False
    assert bot.error_alert_handler is None
    assert isinstance(bot.mention_idempotency, IdempotencyGuard)
    assert bot._check_user_not_restricted in bot._checks

    bot_with_alerts = GrouchiBot(connect_db=True)
    assert bot_with_alerts.enable_error_alerts is True
    assert bot_with_alerts.error_alert_handler is None


async def test_check_user_not_restricted_paths():
    bot = GrouchiBot(connect_db=False)

    # Missing guild or author skips DB lookup
    with patch("core.bot.check_user_restriction", new=AsyncMock()) as mock_check:
        assert await bot._check_user_not_restricted(make_mock_context(guild=None, author_id=222)) is True
        assert await bot._check_user_not_restricted(make_mock_context(guild=make_mock_guild(), author_id=None)) is True
    mock_check.assert_not_awaited()

    guild = make_mock_guild()
    ctx = make_mock_context(guild=guild, author_id=222)

    with patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot._check_user_not_restricted(ctx) is True
    mock_check.assert_awaited_once_with(
        guild_id=111,
        user=ctx.author,
        guild=guild,
        refresh_member=False,
        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
    )

    edited_ctx = make_mock_context(guild=guild, author_id=222)
    edited_ctx.message = MagicMock(spec=discord.Message, edited_at=datetime.now(UTC))
    with patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check:
        assert await bot._check_user_not_restricted(edited_ctx) is True
    mock_check.assert_awaited_once_with(
        guild_id=111,
        user=edited_ctx.author,
        guild=guild,
        refresh_member=True,
        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
    )

    timeout = make_timeout()
    timeout_restriction = TimeoutRestriction(expires_at=timeout.expires_at)
    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)),
        pytest.raises(UserRestrictedCheckFailure) as exc_info,
    ):
        await bot._check_user_not_restricted(ctx)
    assert exc_info.value.restriction == timeout_restriction

    blocked_restriction = BlockedRoleRestriction()
    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedCheckFailure) as blocked_exc,
    ):
        await bot._check_user_not_restricted(ctx)
    assert blocked_exc.value.restriction == blocked_restriction

    for lookup_err, expected_exc in (
        (TimeoutLookupError("db down"), DatabaseUnavailableCheckFailure),
        (ServerConfigLookupError("cfg down"), DatabaseUnavailableCheckFailure),
        (RestrictionVerificationError("fetch failed"), RestrictionVerificationCheckFailure),
    ):
        with (
            patch("core.bot.check_user_restriction", new=AsyncMock(side_effect=lookup_err)),
            pytest.raises(expected_exc),
        ):
            await bot._check_user_not_restricted(ctx)


async def test_daily_snapshot_and_maintenance_runs_maintenance_after_snapshot_and_handles_guards():
    day = date(2026, 12, 11)
    curr_time = datetime(2026, 12, 11, 0, 5, 0, tzinfo=UTC)

    # 1. Bot not ready -> capture_bot_guild_snapshots returns None -> skips maintenance
    bot = GrouchiBot(connect_db=True)
    with (
        patch("core.bot.capture_bot_guild_snapshots", new=AsyncMock(return_value=None)) as mock_snapshot,
        patch("core.bot.run_daily_maintenance", new=AsyncMock()) as mock_maintenance,
    ):
        assert await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) is None
    mock_snapshot.assert_awaited_once_with(bot=bot, day=day, curr_time=curr_time)
    mock_maintenance.assert_not_awaited()

    # 2. Snapshot captured -> runs snapshot then maintenance in order, forwarding `connect_db`
    call_order: list[str] = []

    async def _snapshot_side_effect(**_kwargs) -> int:
        call_order.append("snapshot")
        return 4

    async def _maintenance_side_effect(**_kwargs) -> bool:
        call_order.append("maintenance")
        return True

    for connect_db in (True, False):
        call_order.clear()
        bot_cfg = GrouchiBot(connect_db=connect_db)
        with (
            patch("core.bot.capture_bot_guild_snapshots", new=AsyncMock(side_effect=_snapshot_side_effect)),
            patch(
                "core.bot.run_daily_maintenance", new=AsyncMock(side_effect=_maintenance_side_effect)
            ) as mock_maintenance,
        ):
            assert await bot_cfg._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time) == 4
        assert call_order == ["snapshot", "maintenance"]
        mock_maintenance.assert_awaited_once_with(curr_time=curr_time, connect_db=connect_db)

    # 3. Snapshot failure propagates without running maintenance (MetricsCollector retries both together)
    with (
        patch("core.bot.capture_bot_guild_snapshots", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("core.bot.run_daily_maintenance", new=AsyncMock()) as mock_maintenance,
        pytest.raises(RuntimeError, match="db down"),
    ):
        await bot._run_daily_snapshot_and_maintenance(day=day, curr_time=curr_time)
    mock_maintenance.assert_not_awaited()


async def test_on_ready_schedules_fallback_availability_maintenance_only_when_metrics_disabled():
    fake_user = MagicMock(id=999)
    fake_user.__str__ = MagicMock(return_value="GrouchiBot#0001")

    # 1. connect_db=True, enable_metrics=False -> starts single fallback loop and cancels it on close()
    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=False)
    loop_started = asyncio.Event()
    loop_blocker = asyncio.Event()

    async def _fake_loop(*, is_closed: Callable[[], bool], connect_db: bool) -> None:
        assert is_closed == bot.is_closed
        assert connect_db is True
        loop_started.set()
        await loop_blocker.wait()

    mock_loop = MagicMock(side_effect=_fake_loop)

    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("core.bot.run_daily_maintenance_loop", new=mock_loop),
        patch("core.bot.run_daily_levelup_loop", new=AsyncMock(return_value=None)),
        patch("core.bot.run_guild_roster_watch_loop", new=AsyncMock(return_value=None)),
        patch("core.lifecycle.close_client", new=AsyncMock()),
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()),
    ):
        try:
            await bot.on_ready()
            await asyncio.wait_for(loop_started.wait(), timeout=2.0)

            task = bot._daily_availability_maintenance_task
            assert task is not None
            assert task in bot._background_tasks
            assert not task.done()
            assert mock_loop.call_count == 1

            # Subsequent reconnect on_ready does not spawn a duplicate maintenance task
            await bot.on_ready()
            assert bot._daily_availability_maintenance_task is task
            assert mock_loop.call_count == 1
        finally:
            await bot.close()

        assert task.done()
        assert bot._daily_availability_maintenance_task is None
        assert len(bot._background_tasks) == 0

    # 2. connect_db=False, enable_metrics=False -> schedules nothing
    bot_no_db = GrouchiBot(connect_db=False, enable_error_alerts=False, enable_metrics=False)
    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("core.bot.run_daily_maintenance_loop", new=MagicMock()) as mock_no_db_loop,
        patch("core.bot.run_daily_levelup_loop", new=MagicMock()) as mock_no_db_levelup_loop,
        patch("core.bot.run_guild_roster_watch_loop", new=MagicMock()) as mock_no_db_guild_watch_loop,
    ):
        await bot_no_db.on_ready()
    assert bot_no_db._daily_availability_maintenance_task is None
    assert bot_no_db._daily_levelup_task is None
    assert bot_no_db._guild_roster_watch_task is None
    assert len(bot_no_db._background_tasks) == 0
    mock_no_db_loop.assert_not_called()
    mock_no_db_levelup_loop.assert_not_called()
    mock_no_db_guild_watch_loop.assert_not_called()

    # 3. enable_metrics=True with MetricsCollector -> delegates to snapshot_fn instead of fallback loop
    bot_metrics = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=True)
    collector = MagicMock()
    collector.capture_snapshot_if_due = AsyncMock(return_value=True)
    bot_metrics.metrics_collector = collector
    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("core.bot.run_daily_maintenance_loop", new=MagicMock()) as mock_metrics_loop,
        patch("core.bot.run_daily_levelup_loop", new=AsyncMock(return_value=None)),
        patch("core.bot.run_guild_roster_watch_loop", new=AsyncMock(return_value=None)),
    ):
        await bot_metrics.on_ready()
        await asyncio.gather(*list(bot_metrics._background_tasks))
    collector.capture_snapshot_if_due.assert_awaited_once_with()
    assert bot_metrics._daily_availability_maintenance_task is None
    mock_metrics_loop.assert_not_called()


@pytest.mark.parametrize("enable_metrics", [True, False])
async def test_on_ready_schedules_daily_levelup_scheduler_and_deduplicates_reconnects(enable_metrics: bool):
    fake_user = MagicMock(id=999)
    fake_user.__str__ = MagicMock(return_value="GrouchiBot#0001")

    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=enable_metrics)
    if enable_metrics:
        collector = MagicMock()
        collector.capture_snapshot_if_due = AsyncMock(return_value=True)
        collector.aclose = AsyncMock()
        bot.metrics_collector = collector

    loop_started = asyncio.Event()
    loop_blocker = asyncio.Event()

    async def _fake_levelup_loop(*, bot: GrouchiBot, connect_db: bool) -> None:
        assert connect_db is True
        assert bot.connect_db is True
        loop_started.set()
        await loop_blocker.wait()

    mock_levelup_loop = MagicMock(side_effect=_fake_levelup_loop)
    mock_maintenance_loop = AsyncMock(return_value=None)

    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("core.bot.run_daily_levelup_loop", new=mock_levelup_loop),
        patch("core.bot.run_guild_roster_watch_loop", new=AsyncMock(return_value=None)),
        patch("core.bot.run_daily_maintenance_loop", new=mock_maintenance_loop),
        patch("core.lifecycle.close_client", new=AsyncMock()),
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()),
    ):
        try:
            await bot.on_ready()
            await asyncio.wait_for(loop_started.wait(), timeout=2.0)

            task = bot._daily_levelup_task
            assert task is not None
            assert task in bot._background_tasks
            assert not task.done()
            assert mock_levelup_loop.call_count == 1

            # Reconnect on_ready keeps the active scheduler task without spawning a duplicate.
            await bot.on_ready()
            assert bot._daily_levelup_task is task
            assert mock_levelup_loop.call_count == 1
        finally:
            await bot.close()

        assert task.done()
        assert bot._daily_levelup_task is None
        assert len(bot._background_tasks) == 0


@pytest.mark.parametrize("enable_metrics", [True, False])
async def test_on_ready_schedules_guild_roster_watch_scheduler_and_deduplicates_reconnects(enable_metrics: bool):
    fake_user = MagicMock(id=999)
    fake_user.__str__ = MagicMock(return_value="GrouchiBot#0001")

    bot = GrouchiBot(connect_db=True, enable_error_alerts=False, enable_metrics=enable_metrics)
    if enable_metrics:
        collector = MagicMock()
        collector.capture_snapshot_if_due = AsyncMock(return_value=True)
        collector.aclose = AsyncMock()
        bot.metrics_collector = collector

    loop_started = asyncio.Event()
    loop_blocker = asyncio.Event()

    async def _fake_guild_watch_loop(*, bot: GrouchiBot, connect_db: bool) -> None:
        assert connect_db is True
        assert bot.connect_db is True
        loop_started.set()
        await loop_blocker.wait()

    mock_guild_watch_loop = MagicMock(side_effect=_fake_guild_watch_loop)
    mock_levelup_loop = AsyncMock(return_value=None)
    mock_maintenance_loop = AsyncMock(return_value=None)

    with (
        patch.object(GrouchiBot, "user", new_callable=PropertyMock, return_value=fake_user),
        patch("core.bot.run_guild_roster_watch_loop", new=mock_guild_watch_loop),
        patch("core.bot.run_daily_levelup_loop", new=mock_levelup_loop),
        patch("core.bot.run_daily_maintenance_loop", new=mock_maintenance_loop),
        patch("core.lifecycle.close_client", new=AsyncMock()),
        patch("core.lifecycle.close_classicrank_client", new=AsyncMock()),
    ):
        try:
            await bot.on_ready()
            await asyncio.wait_for(loop_started.wait(), timeout=2.0)

            task = bot._guild_roster_watch_task
            assert task is not None
            assert task in bot._background_tasks
            assert not task.done()
            assert mock_guild_watch_loop.call_count == 1

            # Reconnect on_ready keeps the active scheduler task without spawning a duplicate.
            await bot.on_ready()
            assert bot._guild_roster_watch_task is task
            assert mock_guild_watch_loop.call_count == 1
        finally:
            await bot.close()

        assert task.done()
        assert bot._guild_roster_watch_task is None
        assert len(bot._background_tasks) == 0


async def test_on_message_edit_filters_bots_unchanged_stale_and_processes_recent_edits():
    bot = GrouchiBot(connect_db=False)
    fake_bot_id = 777777777777777777

    def make_msg(
        *,
        content: str = "hi",
        attachment_ids: tuple[int, ...] = (),
        created_at: datetime | None = None,
        is_bot: bool = False,
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = MagicMock(spec=discord.Member)
        msg.author.bot = is_bot
        msg.attachments = [MagicMock(id=att_id) for att_id in attachment_ids]
        msg.created_at = created_at if created_at is not None else datetime.now(UTC)
        return msg

    with patch.object(bot, "process_commands", new=AsyncMock()) as mock_process:
        # Edits before bot.user is populated are ignored even when content looks like a mention
        await bot.on_message_edit(
            make_msg(content="before"),
            make_msg(content=f"<@{fake_bot_id}> help"),
        )
        mock_process.assert_not_awaited()

        bot._connection.user = MagicMock(id=fake_bot_id)

        # Bot edits ignored
        await bot.on_message_edit(
            make_msg(content=f"<@{fake_bot_id}> before"),
            make_msg(content=f"<@{fake_bot_id}> edited", is_bot=True),
        )
        mock_process.assert_not_awaited()

        # Normal chat edits without a leading bot mention prefix are ignored early
        for non_command_content in (
            "after",
            "<@999> help",
            f"hey <@{fake_bot_id}> help",
            f"<@{fake_bot_id}>",
        ):
            await bot.on_message_edit(
                make_msg(content="before"),
                make_msg(content=non_command_content),
            )
        mock_process.assert_not_awaited()

        # Unchanged content & attachments (e.g. embed unfurl) ignored
        await bot.on_message_edit(
            make_msg(content=f"<@{fake_bot_id}> same", attachment_ids=(1, 2)),
            make_msg(content=f"<@{fake_bot_id}> same", attachment_ids=(1, 2)),
        )
        mock_process.assert_not_awaited()

        # Stale edit (> COMMAND_EDIT_MAX_AGE) ignored
        stale_time = datetime.now(UTC) - COMMAND_EDIT_MAX_AGE - timedelta(seconds=1)
        await bot.on_message_edit(
            make_msg(content=f"<@{fake_bot_id}> before"),
            make_msg(content=f"<@{fake_bot_id}> after", created_at=stale_time),
        )
        mock_process.assert_not_awaited()

        # Recent content edit with standard mention prefix re-processed
        edited = make_msg(
            content=f"<@{fake_bot_id}> after",
            created_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        await bot.on_message_edit(make_msg(content=f"<@{fake_bot_id}> before"), edited)
        mock_process.assert_awaited_once_with(edited)

        # Legacy nickname mention prefix re-processed
        mock_process.reset_mock()
        legacy_edited = make_msg(
            content=f"<@!{fake_bot_id}> after",
            created_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        await bot.on_message_edit(make_msg(content="before"), legacy_edited)
        mock_process.assert_awaited_once_with(legacy_edited)

        # Naive UTC timestamp within 15 minutes and attachment change re-processed
        mock_process.reset_mock()
        naive_recent = (datetime.now(UTC) - timedelta(minutes=2)).replace(tzinfo=None)
        att_changed = make_msg(
            content=f"<@{fake_bot_id}> same",
            attachment_ids=(99,),
            created_at=naive_recent,
        )
        await bot.on_message_edit(
            make_msg(content=f"<@{fake_bot_id}> same", attachment_ids=()),
            att_changed,
        )
        mock_process.assert_awaited_once_with(att_changed)


async def test_process_commands_enforces_global_timeout_and_dispatches_on_edit():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ServerConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = make_mock_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = TimeoutRestriction(expires_at=expires_at)

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)),
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args is not None
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)

        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        assert mock_reply.await_args is not None
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    mock_show.assert_not_awaited()

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=BlockedRoleRestriction())),
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args is not None
        assert mock_reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
        assert mock_reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS
    mock_show.assert_not_awaited()

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock()) as mock_show,
    ):
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
    mock_show.assert_awaited_once()

    # Regression: edited messages where Discord omits `member` (after.author is a plain discord.User without roles)
    # still resolve fresh member roles via guild.fetch_member and block access.
    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222
    plain_user.bot = False
    blocked_role = MagicMock(spec=discord.Role)
    blocked_role.id = 999
    fetched_blocked_member = MagicMock(spec=discord.Member)
    fetched_blocked_member.id = 222
    fetched_blocked_member.roles = [blocked_role]
    guild.fetch_member = AsyncMock(return_value=fetched_blocked_member)

    before_msg = make_msg(f"<@{fake_bot_user.id}> hello")
    before_msg.author = plain_user
    after_msg = make_msg(f"<@{fake_bot_user.id}> config show")
    after_msg.author = plain_user
    after_msg.edited_at = datetime.now(UTC)

    blocked_cfg = make_server_config(server_id=111, blocked_role_ids=[999])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.on_message_edit(before_msg, after_msg)
        await asyncio.sleep(0)
    guild.fetch_member.assert_awaited_once_with(222)
    mock_show.assert_not_awaited()
    assert mock_reply.await_args is not None
    assert mock_reply.await_args.args == (BOT_ACCESS_DENIED_ERROR,)
    assert mock_reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS


async def test_mention_idempotency_allows_retries_until_success_then_deduplicates_edits():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ServerConfigCog(bot))
    await bot.add_cog(HelpCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = make_mock_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int = 9001, msg_guild: MagicMock | None = guild) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = msg_guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # 1. Unknown command does not mark message processed -> editing to bare `config` usage runs.
    # 2. Bare `config` usage does not mark processed -> editing to `config show` succeeds and marks processed.
    # 3. Subsequent edit to `help` or unknown command on same message ID is silently ignored.
    async def succeed_show(*, context):
        mark_mention_command_succeeded(context=context)

    mock_timeout = AsyncMock(return_value=None)
    with (
        patch("core.bot.check_user_restriction", new=mock_timeout),
        patch("core.metrics_hooks.check_user_restriction", new=mock_timeout),
        patch("cogs.server_config.handle_server_config_usage", new=AsyncMock()) as mock_usage,
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock(side_effect=succeed_show)) as mock_show,
        patch("cogs.help.handle_help", new=AsyncMock()) as mock_help,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> badcmd"))
        await asyncio.sleep(0)
        assert mock_reply.await_args is not None
        assert mock_reply.await_args.args == ('No command called "badcmd" found.',)
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> badcmd"),
            make_msg(f"<@{fake_bot_user.id}> config"),
        )
        await asyncio.sleep(0)
        mock_usage.assert_awaited_once()
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        mock_show.assert_awaited_once()
        assert bot.mention_idempotency.contains(("111", "9001")) is True

        mock_timeout.reset_mock()
        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config show"),
            make_msg(f"<@{fake_bot_user.id}> help"),
        )
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help"),
            make_msg(f"<@{fake_bot_user.id}> stillbad"),
        )
        await asyncio.sleep(0)
        mock_help.assert_not_awaited()
        mock_timeout.assert_not_awaited()
        mock_reply.assert_not_awaited()

    # Non-command chat edits bypass the lock/cache cleanly.
    await bot.on_message_edit(
        make_msg("hello", message_id=9002),
        make_msg("hello!", message_id=9002),
    )
    assert bot.mention_idempotency.contains(("111", "9002")) is False

    # DM commands track ("dm", message_id) and ignore follow-up edits once succeeded.
    async def succeed_help(*, bot, context):
        mark_mention_command_succeeded(context=context)

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.help.handle_help", new=AsyncMock(side_effect=succeed_help)) as mock_help,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None))
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None),
            make_msg(f"<@{fake_bot_user.id}> help again", message_id=9003, msg_guild=None),
        )
        await asyncio.sleep(0)
    mock_help.assert_awaited_once()
    assert bot.mention_idempotency.contains(("dm", "9003")) is True


async def test_mention_idempotency_serializes_concurrent_invocations_and_leaves_errors_unmarked():
    bot = GrouchiBot(connect_db=False)
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ServerConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = make_mock_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # Unhandled DB error leaves message unmarked so editing can retry.
    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "cogs.server_config.handle_show_server_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("db down"))),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()),
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9100))
        await asyncio.sleep(0)
    assert bot.mention_idempotency.contains(("111", "9100")) is False

    # Concurrent edits on the same message_id execute once and deduplicate the second call.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_show(*, context):
        started.set()
        await release.wait()
        mark_mention_command_succeeded(context=context)

    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.server_config.handle_show_server_config", new=AsyncMock(side_effect=slow_show)) as mock_show,
    ):
        t1 = asyncio.create_task(bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101)))
        await started.wait()
        t2 = asyncio.create_task(
            bot.on_message_edit(
                make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101),
                make_msg(f"<@{fake_bot_user.id}> config view", message_id=9101),
            )
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2)

    mock_show.assert_awaited_once()
    assert bot.mention_idempotency.contains(("111", "9101")) is True


async def test_bot_database_error_handling_in_checks():
    bot = GrouchiBot(connect_db=True, enable_error_alerts=False)

    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = MagicMock(id=111)
    interaction.guild_id = 111
    interaction.user = MagicMock(id=222)
    interaction.type = discord.InteractionType.application_command
    with (
        patch(
            "core.command_tree.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))
        ),
        pytest.raises(DatabaseUnavailableCheckFailure),
    ):
        await bot.tree.interaction_check(interaction)

    context = MagicMock(spec=commands.Context)
    context.guild = MagicMock(id=111)
    context.author = MagicMock(id=222)
    context.message = MagicMock(edited_at=None)
    with (
        patch("core.bot.check_user_restriction", new=AsyncMock(side_effect=DatabaseUnavailableError("pg down"))),
        pytest.raises(DatabaseUnavailableCheckFailure),
    ):
        await bot._check_user_not_restricted(context)


async def test_all_registered_slash_commands_define_explicit_defer_policy():
    from utils.interactions import SLASH_DEFER_POLICY_EXTRA_KEY, SlashDeferPolicy

    bot = GrouchiBot(connect_db=False)
    await bot.setup_hook()
    try:
        leaf_commands = [cmd for cmd in bot.tree.walk_commands() if isinstance(cmd, app_commands.Command)]
        assert len(leaf_commands) > 0
        policies_by_name: dict[str, SlashDeferPolicy] = {}
        for cmd in leaf_commands:
            policy = cmd.extras.get(SLASH_DEFER_POLICY_EXTRA_KEY)
            assert isinstance(policy, SlashDeferPolicy), (
                f"Slash command {cmd.qualified_name!r} is missing a SlashDeferPolicy in extras"
            )
            policies_by_name[cmd.qualified_name] = policy

        assert policies_by_name["party edit"] is SlashDeferPolicy.EPHEMERAL
        assert policies_by_name["availability"] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
        assert {name for name, policy in policies_by_name.items() if policy is SlashDeferPolicy.NONE} == {
            "time",
            "party create",
            "party join",
            "rotation create",
        }
        assert {name for name, policy in policies_by_name.items() if policy is SlashDeferPolicy.PUBLIC_IF_USER} == {
            "party add",
        }
        assert {name for name, policy in policies_by_name.items() if policy is SlashDeferPolicy.EPHEMERAL_IF_USER} == {
            "rotation member add",
        }
        assert policies_by_name["rotation view"] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
        assert policies_by_name["rotation availability"] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
        assert policies_by_name["characters noreg"] is SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC
    finally:
        await bot.close()
