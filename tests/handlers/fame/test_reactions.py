import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from handlers.fame.common import (
    PendingFameReplyTracker,
    finalize_fame_reply_message,
    send_fame_reply_message,
)
from handlers.fame.reactions import (
    FameMessageEditDebouncer,
    FameReplyEditOutcome,
    edit_fame_reply_message,
    handle_fame_reaction,
)
from services.context import GuildContext
from services.fame.common import ResolvedFameReactionEmoji
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    FameReplyReactionCheck,
    FameReplyReactionUpdate,
)
from utils.lock import KeyedAsyncLock

_UNSET = object()


def _make_bot(*, bot_id: int | None = 999, guild: MagicMock | None = None) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    if bot_id is None:
        bot.user = None
    else:
        bot.user = MagicMock(spec=discord.ClientUser)
        bot.user.id = bot_id
    bot.get_guild = MagicMock(return_value=guild)
    bot.get_channel = MagicMock(return_value=None)
    bot.get_partial_messageable = MagicMock()
    return bot


def _make_payload(
    *,
    guild_id: int | None = 111,
    channel_id: int = 444,
    message_id: int | None = None,
    user_id: int = 222,
    message_author_id: int | None = 333,
    emoji: object = _UNSET,
    member_bot: bool | None = False,
    member_system: bool = False,
) -> MagicMock:
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.guild_id = guild_id
    payload.channel_id = channel_id
    payload.message_id = message_id if message_id is not None else discord.utils.time_snowflake(datetime.now(UTC))
    payload.user_id = user_id
    payload.message_author_id = message_author_id
    if emoji is _UNSET:
        partial_emoji = MagicMock(spec=discord.PartialEmoji)
        partial_emoji.id = 777
        partial_emoji.name = "plusfame"
        payload.emoji = partial_emoji
    else:
        payload.emoji = emoji

    if member_bot is None:
        payload.member = None
    else:
        member = MagicMock(spec=discord.Member)
        member.id = user_id
        member.bot = member_bot
        member.system = member_system
        payload.member = member
    return payload


@pytest.mark.parametrize(
    "payload_kwargs",
    [
        {"guild_id": None},
        {"message_id": discord.utils.time_snowflake(datetime.now(UTC) - REACTION_FAME_MAX_AGE - timedelta(minutes=1))},
        {"emoji": None},
        {"emoji": discord.PartialEmoji(name="   ")},
        {"user_id": 999},
        {"message_author_id": 999},
        {"member_bot": True},
        {"member_system": True},
        {"user_id": 222, "message_author_id": 222},
    ],
)
async def test_handle_fame_reaction_early_guards_skip_service_calls(payload_kwargs: dict[str, object]):
    bot = _make_bot(bot_id=999)
    db = MagicMock()
    payload = _make_payload(**payload_kwargs)  # type: ignore[arg-type]

    with (
        patch(
            "handlers.fame.reactions.resolve_fame_reply_reaction",
            new=AsyncMock(return_value=FameReplyReactionCheck(is_fame_message=False)),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_not_awaited()
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_accepts_message_at_exact_24h_boundary():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    msg_id = discord.utils.time_snowflake(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    exact_boundary_now = discord.utils.snowflake_time(msg_id) + REACTION_FAME_MAX_AGE
    payload = _make_payload(message_id=msg_id)

    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = exact_boundary_now

    with (
        patch("handlers.fame.reactions.datetime", mock_datetime),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_record.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id=222,
        receiver_id=333,
        message_id=msg_id,
        delta=1,
    )


async def test_handle_fame_reaction_skips_when_delta_is_none():
    bot = _make_bot()
    db = MagicMock()
    payload = _make_payload()

    with (
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=None)) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_awaited_once_with(
        db=db,
        server_id="111",
        user_id=222,
        reaction_emoji="777",
        reactor=payload.member,
        guild=None,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()


async def test_handle_fame_reaction_checks_uncached_reactor_only_when_member_missing():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    payload = _make_payload(member_bot=None)

    with (
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=True)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock()) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_author.assert_not_awaited()
    mock_record.assert_not_awaited()

    with (
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=False)) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_bot_check.assert_awaited_once_with(bot=bot, guild=guild, user_id=222)
    mock_record.assert_awaited_once()


@pytest.mark.parametrize("resolved_author_id", [None, 222])
async def test_handle_fame_reaction_skips_when_author_missing_or_self(resolved_author_id: int | None):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(guild=guild)
    db = MagicMock()
    payload = _make_payload(user_id=222, message_author_id=None)

    with (
        patch(
            "handlers.fame.reactions.resolve_fame_reply_reaction",
            new=AsyncMock(return_value=FameReplyReactionCheck(is_fame_message=False)),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=1)),
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=resolved_author_id)),
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_record.assert_not_awaited()


@pytest.mark.parametrize(
    ("bot_id", "emoji", "expected_emoji_str", "delta"),
    [
        (999, discord.PartialEmoji(name="plusfame", id=777), "777", 1),
        (None, discord.PartialEmoji(name="👎"), "👎", -1),
    ],
)
async def test_handle_fame_reaction_records_fame_with_and_without_bot_user(
    bot_id: int | None,
    emoji: discord.PartialEmoji,
    expected_emoji_str: str,
    delta: int,
):
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=bot_id, guild=guild)
    db = MagicMock()
    payload = _make_payload(emoji=emoji)

    with (
        patch(
            "handlers.fame.reactions.resolve_fame_reply_reaction",
            new=AsyncMock(return_value=FameReplyReactionCheck(is_fame_message=False)),
        ),
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=delta)) as mock_delta,
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock()) as mock_bot_check,
        patch("handlers.fame.reactions.resolve_reaction_author_id", new=AsyncMock(return_value=333)) as mock_author,
        patch("handlers.fame.reactions.record_reaction_fame", new=AsyncMock()) as mock_record,
    ):
        await handle_fame_reaction(bot=bot, db=db, payload=payload)

    mock_delta.assert_awaited_once_with(
        db=db,
        server_id="111",
        user_id=222,
        reaction_emoji=expected_emoji_str,
        reactor=payload.member,
        guild=guild,
    )
    mock_bot_check.assert_not_awaited()
    mock_author.assert_awaited_once_with(bot=bot, payload=payload, guild=guild)
    mock_record.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id=222,
        receiver_id=333,
        message_id=payload.message_id,
        delta=delta,
    )


async def test_handle_fame_reaction_routes_tracked_fame_reply_regardless_of_age_and_debounces():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    old_msg_id = discord.utils.time_snowflake(datetime.now(UTC) - timedelta(days=30))
    payload = _make_payload(
        message_id=old_msg_id,
        user_id=444,
        message_author_id=999,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=None,
    )
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        message_id=old_msg_id,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )
    debouncer = MagicMock(spec=FameMessageEditDebouncer)

    with (
        patch(
            "handlers.fame.reactions.resolve_fame_reply_reaction",
            new=AsyncMock(return_value=FameReplyReactionCheck(is_fame_message=True, ready=True)),
        ),
        patch("handlers.fame.reactions.is_bot_or_unresolvable", new=AsyncMock(return_value=False)),
        patch(
            "handlers.fame.reactions.record_fame_reply_reaction",
            new=AsyncMock(return_value=update),
        ) as mock_record_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_general_delta,
    ):
        await handle_fame_reaction(bot=bot, db=None, payload=payload, debouncer=debouncer)

    mock_record_reply.assert_awaited_once_with(guild_id=111, message_id=old_msg_id, giver_id=444)
    debouncer.schedule.assert_called_once_with(bot=bot, update=update)
    mock_general_delta.assert_not_awaited()

    # Ineligible (ready=False) or uncached bot reactor stops without recording or falling through
    with (
        patch(
            "handlers.fame.reactions.resolve_fame_reply_reaction",
            new=AsyncMock(return_value=FameReplyReactionCheck(is_fame_message=True, ready=False)),
        ),
        patch("handlers.fame.reactions.record_fame_reply_reaction", new=AsyncMock()) as mock_record_reply,
        patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock()) as mock_general_delta,
    ):
        await handle_fame_reaction(bot=bot, db=None, payload=payload, debouncer=debouncer)
    mock_record_reply.assert_not_awaited()
    mock_general_delta.assert_not_awaited()


async def test_edit_fame_reply_message_uses_partial_message_and_handles_http_errors():
    partial_msg = MagicMock()
    partial_msg.edit = AsyncMock()
    channel = MagicMock()
    channel.get_partial_message = MagicMock(return_value=partial_msg)
    bot = _make_bot()
    bot.get_channel.return_value = None
    bot.get_partial_messageable.return_value = channel

    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        message_id=888,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=3,
    )
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.APPLIED
    bot.get_partial_messageable.assert_called_once_with(444, guild_id=111)
    partial_msg.edit.assert_awaited_once()
    edit_kwargs = partial_msg.edit.await_args.kwargs
    assert edit_kwargs["content"] == (
        "<@222> and 3 other members have raised <@333>'s level of fame. "
        "React to this message with 👍 to also raise their level of fame."
    )
    assert isinstance(edit_kwargs["allowed_mentions"], discord.AllowedMentions)
    assert edit_kwargs["allowed_mentions"].users is False

    partial_msg.edit.side_effect = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.TERMINAL_ERROR

    partial_msg.edit.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.TERMINAL_ERROR

    partial_msg.edit.side_effect = discord.HTTPException(MagicMock(status=500, reason="Error"), "Server error")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.RETRYABLE_ERROR

    partial_msg.edit.side_effect = TimeoutError("timed out")
    assert await edit_fame_reply_message(bot=bot, update=update) is FameReplyEditOutcome.RETRYABLE_ERROR


async def test_fame_message_edit_debouncer_coalesces_monotonic_and_cancels_cleanly():
    bot = _make_bot()
    debouncer = FameMessageEditDebouncer(delay_seconds=0.02, max_tracked_counts=2)
    applied_counts: list[int] = []
    edit_gate = asyncio.Event()

    def _make_update(msg_id: int, count: int) -> FameReplyReactionUpdate:
        return FameReplyReactionUpdate(
            server_id=111,
            channel_id=444,
            message_id=msg_id,
            actor_id=222,
            display_target_ids=(333,),
            emoji_display="👍",
            join_count=count,
        )

    async def fake_edit(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        applied_counts.append(update.join_count)
        if update.join_count == 3:
            await edit_gate.wait()
        return FameReplyEditOutcome.APPLIED

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_edit):
        # Rapid burst coalesces to max count (3), ignoring lower out-of-order count (2)
        debouncer.schedule(bot=bot, update=_make_update(888, 1))
        debouncer.schedule(bot=bot, update=_make_update(888, 3))
        debouncer.schedule(bot=bot, update=_make_update(888, 2))
        await asyncio.sleep(0.04)
        assert applied_counts == [3]

        # New higher count arriving while 3 is in-flight runs in the next loop iteration
        debouncer.schedule(bot=bot, update=_make_update(888, 4))
        edit_gate.set()
        await asyncio.sleep(0.04)
        assert applied_counts == [3, 4]

        # Stale count <= last applied (4) is ignored
        debouncer.schedule(bot=bot, update=_make_update(888, 4))
        await asyncio.sleep(0.03)
        assert applied_counts == [3, 4]

        # Eviction keeps _last_applied_counts bounded by max_tracked_counts=2
        debouncer.schedule(bot=bot, update=_make_update(889, 1))
        debouncer.schedule(bot=bot, update=_make_update(890, 1))
        await asyncio.sleep(0.04)
        assert len(debouncer._last_applied_counts) == 2

    # aclose cancels pending tasks without waiting for long sleep
    long_debouncer = FameMessageEditDebouncer(delay_seconds=60.0)
    long_debouncer.schedule(bot=bot, update=_make_update(999, 1))
    assert 999 in long_debouncer._tasks
    await long_debouncer.aclose()
    assert long_debouncer._tasks == {}
    assert long_debouncer._pending == {}


async def test_fame_message_edit_debouncer_retries_transient_errors_once_and_stops_on_terminal():
    bot = _make_bot()

    def _make_update(msg_id: int, count: int) -> FameReplyReactionUpdate:
        return FameReplyReactionUpdate(
            server_id=111,
            channel_id=444,
            message_id=msg_id,
            actor_id=222,
            display_target_ids=(333,),
            emoji_display="👍",
            join_count=count,
        )

    # Single retryable failure retries once and succeeds, recording join_count only after APPLIED
    retry_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    retry_outcomes = [FameReplyEditOutcome.RETRYABLE_ERROR, FameReplyEditOutcome.APPLIED]
    retry_calls: list[int] = []

    async def fake_retry_then_ok(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        retry_calls.append(update.join_count)
        return retry_outcomes.pop(0)

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_retry_then_ok):
        retry_debouncer.schedule(bot=bot, update=_make_update(700, 1))
        await asyncio.sleep(0.05)

    assert retry_calls == [1, 1]
    assert retry_debouncer._last_applied_counts.get(700) == 1

    # Repeated retryable failures stop after 1 retry without poisoning _last_applied_counts
    fail_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    fail_calls: list[int] = []

    async def fake_always_retryable(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        fail_calls.append(update.join_count)
        return FameReplyEditOutcome.RETRYABLE_ERROR

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_always_retryable):
        fail_debouncer.schedule(bot=bot, update=_make_update(701, 2))
        await asyncio.sleep(0.06)

    assert fail_calls == [2, 2]
    assert 701 not in fail_debouncer._last_applied_counts
    assert fail_debouncer._pending == {}

    # Terminal error stops immediately without retrying and leaves _pending clean
    term_debouncer = FameMessageEditDebouncer(delay_seconds=0.01)
    term_calls: list[int] = []

    async def fake_terminal(*, bot: discord.Client, update: FameReplyReactionUpdate) -> FameReplyEditOutcome:
        del bot
        term_calls.append(update.join_count)
        return FameReplyEditOutcome.TERMINAL_ERROR

    with patch("handlers.fame.reactions.edit_fame_reply_message", side_effect=fake_terminal):
        term_debouncer.schedule(bot=bot, update=_make_update(702, 1))
        await asyncio.sleep(0.04)

    assert term_calls == [1]
    assert 702 not in term_debouncer._last_applied_counts
    assert term_debouncer._pending == {}


async def test_handle_fame_reaction_waits_for_in_flight_finalize_persistence_lock():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    shared_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    events: list[str] = []
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    sent_msg = MagicMock(spec=discord.Message, id=123456)
    sent_msg.add_reaction = AsyncMock()
    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")

    async def slow_persist(**kwargs):
        del kwargs
        events.append("persist_start")
        persist_started.set()
        await release_persist.wait()
        events.append("persist_done")
        return True

    async def fake_resolve(**kwargs):
        del kwargs
        events.append("resolve_reaction")
        return FameReplyReactionCheck(is_fame_message=True, ready=True)

    payload = _make_payload(
        message_id=123456,
        user_id=444,
        message_author_id=999,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=False,
    )

    with (
        patch("handlers.fame.common.persist_fame_message_safely", side_effect=slow_persist),
        patch("handlers.fame.reactions.resolve_fame_reply_reaction", side_effect=fake_resolve),
        patch("handlers.fame.reactions.record_fame_reply_reaction", new=AsyncMock(return_value=None)),
    ):
        finalize_task = asyncio.create_task(
            finalize_fame_reply_message(
                ctx=GuildContext(db=None, guild_id=111),
                sent_message=sent_msg,
                channel_id=444,
                actor_id=222,
                target_ids=[333],
                join_emoji=join_emoji,
                message_locks=shared_locks,
            )
        )
        await persist_started.wait()
        reaction_task = asyncio.create_task(
            handle_fame_reaction(
                bot=bot,
                db=None,
                payload=payload,
                message_locks=shared_locks,
            )
        )
        await asyncio.sleep(0)
        assert events == ["persist_start"]
        release_persist.set()
        await asyncio.gather(finalize_task, reaction_task)

    assert events == ["persist_start", "persist_done", "resolve_reaction"]
    assert len(shared_locks) == 0


async def test_handle_fame_reaction_waits_for_pre_persistence_send_window():
    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    shared_pending = PendingFameReplyTracker()
    shared_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
    events: list[str] = []
    send_started = asyncio.Event()
    release_send = asyncio.Event()
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    sent_msg = MagicMock(spec=discord.Message, id=123456, channel=MagicMock(id=444))
    sent_msg.add_reaction = AsyncMock()
    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")

    async def slow_send_reply() -> discord.Message:
        events.append("send_start")
        send_started.set()
        await release_send.wait()
        events.append("send_done")
        return sent_msg

    async def slow_persist(**kwargs):
        del kwargs
        assert len(shared_pending) == 0
        events.append("persist_start")
        persist_started.set()
        await release_persist.wait()
        events.append("persist_done")
        return True

    async def fake_resolve(**kwargs):
        del kwargs
        events.append("resolve_reaction")
        return FameReplyReactionCheck(is_fame_message=True, ready=True)

    payload = _make_payload(
        channel_id=444,
        message_id=123456,
        user_id=444,
        message_author_id=999,
        emoji=discord.PartialEmoji(name="👍"),
        member_bot=False,
    )
    update = FameReplyReactionUpdate(
        server_id=111,
        channel_id=444,
        message_id=123456,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )

    with (
        patch("handlers.fame.common.persist_fame_message_safely", side_effect=slow_persist),
        patch("handlers.fame.reactions.resolve_fame_reply_reaction", side_effect=fake_resolve),
        patch("handlers.fame.reactions.record_fame_reply_reaction", new=AsyncMock(return_value=update)) as mock_record,
        patch("handlers.fame.reactions.edit_fame_reply_message", new=AsyncMock()) as mock_edit,
    ):
        send_task = asyncio.create_task(
            send_fame_reply_message(
                ctx=GuildContext(db=None, guild_id=111),
                channel_id=444,
                actor_id=222,
                target_ids=[333],
                send_reply=slow_send_reply,
                join_emoji=join_emoji,
                pending_sends=shared_pending,
                message_locks=shared_locks,
            )
        )
        await send_started.wait()
        assert len(shared_pending) == 1

        reaction_task = asyncio.create_task(
            handle_fame_reaction(
                bot=bot,
                db=None,
                payload=payload,
                pending_sends=shared_pending,
                message_locks=shared_locks,
            )
        )
        await asyncio.sleep(0)
        assert events == ["send_start"]

        release_send.set()
        await persist_started.wait()
        await asyncio.sleep(0)
        assert "resolve_reaction" not in events

        release_persist.set()
        await asyncio.gather(send_task, reaction_task)

    assert events == ["send_start", "send_done", "persist_start", "persist_done", "resolve_reaction"]
    mock_record.assert_awaited_once_with(guild_id=111, message_id=123456, giver_id=444)
    mock_edit.assert_awaited_once_with(bot=bot, update=update)
    sent_msg.add_reaction.assert_awaited_once_with("👍")
    assert len(shared_pending) == 0
    assert len(shared_locks) == 0


async def test_pending_fame_reply_tracker_cleanup_timeout_and_validation(caplog: pytest.LogCaptureFixture):
    with pytest.raises(ValueError, match="positive"):
        PendingFameReplyTracker(wait_timeout_seconds=0)

    tracker = PendingFameReplyTracker(wait_timeout_seconds=0.02)
    noop_finish = tracker.start_send(channel_id=None)
    noop_finish()
    assert len(tracker) == 0

    guild = MagicMock(spec=discord.Guild)
    bot = _make_bot(bot_id=999, guild=guild)
    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")
    send_started = asyncio.Event()
    release_send = asyncio.Event()

    async def failing_send() -> discord.Message:
        send_started.set()
        await release_send.wait()
        raise RuntimeError("send failed")

    send_task = asyncio.create_task(
        send_fame_reply_message(
            ctx=GuildContext(db=None, guild_id=111),
            channel_id=444,
            actor_id=222,
            target_ids=[333],
            send_reply=failing_send,
            join_emoji=join_emoji,
            pending_sends=tracker,
        )
    )
    await send_started.wait()
    assert len(tracker) == 1

    # Different channel and human-authored reactions do not wait on channel 444's in-flight send
    await tracker.wait_for_inflight_sends(channel_id=555)
    human_payload = _make_payload(channel_id=444, user_id=444, message_author_id=333)
    with patch("handlers.fame.reactions.resolve_reaction_fame_delta", new=AsyncMock(return_value=None)):
        await handle_fame_reaction(bot=bot, db=None, payload=human_payload, pending_sends=tracker)

    waiter_task = asyncio.create_task(tracker.wait_for_inflight_sends(channel_id=444))
    await asyncio.sleep(0)
    assert not waiter_task.done()

    release_send.set()
    with pytest.raises(RuntimeError, match="send failed"):
        await send_task
    await waiter_task
    assert len(tracker) == 0

    # Timeout logs warning without failing reaction handling
    stalled_finish = tracker.start_send(channel_id=444)
    with caplog.at_level(logging.WARNING, logger="handlers.fame.common"):
        await tracker.wait_for_inflight_sends(channel_id=444)
    assert "Timed out waiting for in-flight fame reply sends in channel 444" in caplog.text
    stalled_finish()
    assert len(tracker) == 0
