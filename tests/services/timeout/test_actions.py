from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from services.context import GuildContext
from services.timeout.actions import (
    ApplyTimeoutResult,
    CancelTimeoutResult,
    apply_mention_timeout,
    apply_user_timeout,
    cancel_mention_timeout,
    cancel_timeout_for_user,
    get_expires_at,
    list_server_timeouts,
)
from services.timeout.errors import TimeoutErrorCode, TimeoutErrorContext, TimeoutServiceError
from tests.factories import make_user_timeout
from utils.duration import DurationErrorCode

ADMIN_ID = 222000000000000001
TARGET_ID = 333000000000000002
NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def _make_member(
    *,
    user_id: int = TARGET_ID,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    return member


def _make_context(*, guild_id: int | None = 111000000000000001, author_id: int = ADMIN_ID) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = MagicMock(spec=discord.Guild, id=guild_id) if guild_id is not None else None
    ctx.author = _make_member(user_id=author_id)
    return ctx


def _assert_timeout_context(error: TimeoutServiceError) -> TimeoutErrorContext:
    assert isinstance(error.context, TimeoutErrorContext)
    return error.context


def test_get_expires_at_zeroes_microseconds_and_normalizes_utc():
    naive_now = datetime(2026, 12, 1, 10, 0, 5, 123456)
    assert get_expires_at(duration=timedelta(minutes=5), curr_time=naive_now) == datetime(
        2026, 12, 1, 10, 5, 5, tzinfo=UTC
    )

    pst_now = datetime(2026, 12, 1, 2, 0, 5, 999999, tzinfo=timezone(timedelta(hours=-8)))
    assert get_expires_at(duration=timedelta(hours=1), curr_time=pst_now) == datetime(2026, 12, 1, 11, 0, 5, tzinfo=UTC)

    fixed_now = datetime(2026, 12, 1, 12, 0, 10, 500000, tzinfo=UTC)
    with patch("services.timeout.actions.resolve_now", return_value=fixed_now):
        assert get_expires_at(duration=timedelta(minutes=2)) == datetime(2026, 12, 1, 12, 2, 10, tzinfo=UTC)


async def test_apply_user_timeout_validation_and_persistence():
    ctx = GuildContext(guild_id=111, curr_time=NOW)

    with (
        patch("services.timeout.actions.update_user_timeout", new=AsyncMock()) as mock_set,
        pytest.raises(TimeoutServiceError) as bot_exc,
    ):
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=TARGET_ID,
            target_is_bot=True,
            target_is_system=True,
            raw_duration="15m",
        )
    assert bot_exc.value.code is TimeoutErrorCode.BOT_TARGET
    assert _assert_timeout_context(bot_exc.value).is_system is False

    with pytest.raises(TimeoutServiceError) as sys_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=TARGET_ID,
            target_is_system=True,
            raw_duration="15m",
        )
    assert sys_exc.value.code is TimeoutErrorCode.BOT_TARGET
    assert _assert_timeout_context(sys_exc.value).is_system is True

    with pytest.raises(TimeoutServiceError) as member_bot_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=_make_member(user_id=TARGET_ID, bot=True),
            raw_duration="15m",
        )
    assert member_bot_exc.value.code is TimeoutErrorCode.BOT_TARGET
    assert _assert_timeout_context(member_bot_exc.value).is_system is False

    with pytest.raises(TimeoutServiceError) as member_sys_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=_make_member(user_id=TARGET_ID, system=True),
            raw_duration="15m",
        )
    assert member_sys_exc.value.code is TimeoutErrorCode.BOT_TARGET
    assert _assert_timeout_context(member_sys_exc.value).is_system is True

    with pytest.raises(TimeoutServiceError) as member_both_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=_make_member(user_id=TARGET_ID, bot=True, system=True),
            raw_duration="15m",
        )
    assert member_both_exc.value.code is TimeoutErrorCode.BOT_TARGET
    assert _assert_timeout_context(member_both_exc.value).is_system is False

    with pytest.raises(TimeoutServiceError) as self_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=ADMIN_ID,
            raw_duration="15m",
        )
    assert self_exc.value.code is TimeoutErrorCode.SELF_TIMEOUT

    with pytest.raises(TimeoutServiceError) as dur_exc:
        await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=TARGET_ID,
            raw_duration="10s",
        )
    assert dur_exc.value.code is DurationErrorCode.TOO_SHORT
    mock_set.assert_not_awaited()

    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    saved = make_user_timeout(server_id=111, user_id=TARGET_ID, moderator_id=ADMIN_ID, expires_at=expires)
    with patch("services.timeout.actions.update_user_timeout", new=AsyncMock(return_value=saved)) as mock_set:
        result = await apply_user_timeout(
            ctx=ctx,
            moderator=ADMIN_ID,
            target=TARGET_ID,
            raw_duration="15m",
        )

    assert result == ApplyTimeoutResult(timeout=saved)
    mock_set.assert_awaited_once()
    assert mock_set.await_args is not None
    kwargs = mock_set.await_args.kwargs
    assert kwargs["server_id"] == 111
    assert kwargs["user_id"] == TARGET_ID
    assert kwargs["moderator_id"] == ADMIN_ID
    assert kwargs["expires_at"].tzinfo == UTC
    assert kwargs["expires_at"].microsecond == 0

    fixed_now = datetime(2026, 12, 2, 10, 0, 0, 500000, tzinfo=UTC)
    now_ctx = GuildContext(guild_id=111, curr_time=fixed_now)
    with patch("services.timeout.actions.update_user_timeout", new=AsyncMock(return_value=saved)) as mock_set_now:
        await apply_user_timeout(
            ctx=now_ctx,
            moderator=_make_member(user_id=ADMIN_ID),
            target=_make_member(user_id=TARGET_ID),
            raw_duration="15m",
        )
    assert mock_set_now.await_args is not None
    assert mock_set_now.await_args.kwargs["expires_at"] == datetime(2026, 12, 2, 10, 15, 0, tzinfo=UTC)


async def test_apply_mention_timeout_resolves_member_and_validates():
    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await apply_mention_timeout(context=dm_ctx, args=f"<@{TARGET_ID}> 15m")

    ctx = _make_context()
    with pytest.raises(TimeoutServiceError) as quote_exc:
        await apply_mention_timeout(context=ctx, args='"unclosed quote 15m')
    assert quote_exc.value.code is TimeoutErrorCode.INVALID_QUOTES

    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutServiceError) as subcmd_exc,
    ):
        await apply_mention_timeout(context=ctx, args="lsit")
    assert subcmd_exc.value.code is TimeoutErrorCode.MEMBER_NOT_FOUND
    subcmd_ctx = _assert_timeout_context(subcmd_exc.value)
    assert subcmd_ctx.token == "lsit"
    assert subcmd_ctx.has_duration is False

    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutServiceError) as missing_exc,
    ):
        await apply_mention_timeout(context=ctx, args="missing_user 15m")
    assert missing_exc.value.code is TimeoutErrorCode.MEMBER_NOT_FOUND
    missing_ctx = _assert_timeout_context(missing_exc.value)
    assert missing_ctx.token == "missing_user"
    assert missing_ctx.has_duration is True

    bot_member = _make_member(user_id=TARGET_ID, bot=True)
    sys_member = _make_member(user_id=TARGET_ID, system=True)
    with patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(side_effect=[bot_member, sys_member])):
        with pytest.raises(TimeoutServiceError) as bot_err:
            await apply_mention_timeout(context=ctx, args=f"<@{TARGET_ID}> 15m")
        assert bot_err.value.code is TimeoutErrorCode.BOT_TARGET
        assert _assert_timeout_context(bot_err.value).is_system is False

        with pytest.raises(TimeoutServiceError) as sys_err:
            await apply_mention_timeout(context=ctx, args=f"<@{TARGET_ID}> 15m")
        assert sys_err.value.code is TimeoutErrorCode.BOT_TARGET
        assert _assert_timeout_context(sys_err.value).is_system is True

    target_member = _make_member(user_id=TARGET_ID)
    expected_result = ApplyTimeoutResult(
        timeout=make_user_timeout(
            server_id=ctx.guild.id,
            user_id=TARGET_ID,
            moderator_id=ADMIN_ID,
            expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
        )
    )
    with (
        patch(
            "services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=target_member)
        ) as mock_resolve,
        patch("services.timeout.actions.apply_user_timeout", new=AsyncMock(return_value=expected_result)) as mock_apply,
    ):
        result = await apply_mention_timeout(context=ctx, args='"Jake Smith" 1h 30m')

    assert result == expected_result
    mock_resolve.assert_awaited_once_with(context=ctx, token="Jake Smith")
    mock_apply.assert_awaited_once_with(
        ctx=GuildContext.from_command(context=ctx),
        moderator=ctx.author,
        target=target_member,
        raw_duration="1h 30m",
    )


async def test_cancel_timeout_for_user_and_cancel_mention_timeout():
    service_ctx = GuildContext(guild_id=111, curr_time=NOW)

    with (
        patch("services.timeout.actions.delete_user_timeout", new=AsyncMock()) as mock_cancel,
        pytest.raises(TimeoutServiceError) as self_cancel_exc,
    ):
        await cancel_timeout_for_user(ctx=service_ctx, moderator=ADMIN_ID, target=ADMIN_ID)
    assert self_cancel_exc.value.code is TimeoutErrorCode.SELF_CANCEL
    mock_cancel.assert_not_awaited()

    removed = make_user_timeout(
        server_id=111,
        user_id=TARGET_ID,
        moderator_id=ADMIN_ID,
        expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )
    with patch(
        "services.timeout.actions.delete_user_timeout", new=AsyncMock(side_effect=[removed, None])
    ) as mock_cancel:
        canceled = await cancel_timeout_for_user(ctx=service_ctx, moderator=ADMIN_ID, target=TARGET_ID)
        not_active = await cancel_timeout_for_user(ctx=service_ctx, moderator=ADMIN_ID, target=TARGET_ID)

    assert canceled == CancelTimeoutResult(user_id=TARGET_ID, canceled=True, timeout=removed)
    assert not_active == CancelTimeoutResult(user_id=TARGET_ID, canceled=False, timeout=None)

    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await cancel_mention_timeout(context=dm_ctx, target=str(TARGET_ID))

    ctx = _make_context()
    for missing in (None, "", "   "):
        with pytest.raises(TimeoutServiceError) as missing_cancel_exc:
            await cancel_mention_timeout(context=ctx, target=missing)
        assert missing_cancel_exc.value.code is TimeoutErrorCode.MISSING_CANCEL_TARGET

    with pytest.raises(TimeoutServiceError) as cancel_quote_exc:
        await cancel_mention_timeout(context=ctx, target='"unclosed')
    assert cancel_quote_exc.value.code is TimeoutErrorCode.INVALID_QUOTES

    with pytest.raises(TimeoutServiceError) as usage_exc:
        await cancel_mention_timeout(context=ctx, target=f"<@{TARGET_ID}> extra")
    assert usage_exc.value.code is TimeoutErrorCode.INVALID_USAGE
    assert _assert_timeout_context(usage_exc.value).subcommand == "cancel"

    with (
        patch("services.timeout.actions.resolve_user_id", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutServiceError) as not_found_exc,
    ):
        await cancel_mention_timeout(context=ctx, target="nobody")
    assert not_found_exc.value.code is TimeoutErrorCode.USER_NOT_FOUND

    with (
        patch("services.timeout.actions.resolve_user_id", new=AsyncMock(return_value=TARGET_ID)) as mock_resolve,
        patch(
            "services.timeout.actions.cancel_timeout_for_user", new=AsyncMock(return_value=canceled)
        ) as mock_cancel_user,
    ):
        res = await cancel_mention_timeout(context=ctx, target='"Jake Smith"')

    assert res == canceled
    mock_resolve.assert_awaited_once_with(context=ctx, token="Jake Smith")
    mock_cancel_user.assert_awaited_once_with(
        ctx=GuildContext.from_command(context=ctx),
        moderator=ctx.author,
        target=TARGET_ID,
    )


async def test_list_server_timeouts():
    ctx = GuildContext(guild_id=111, curr_time=NOW)

    with (
        patch("services.timeout.actions.get_user_timeouts", new=AsyncMock()) as mock_list,
        pytest.raises(TimeoutServiceError) as usage_exc,
    ):
        await list_server_timeouts(ctx=ctx, extra="stray")
    assert usage_exc.value.code is TimeoutErrorCode.INVALID_USAGE
    assert _assert_timeout_context(usage_exc.value).subcommand == "list"
    mock_list.assert_not_awaited()

    expected = [
        make_user_timeout(
            server_id=111,
            user_id=TARGET_ID,
            moderator_id=ADMIN_ID,
            expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
        )
    ]
    with patch("services.timeout.actions.get_user_timeouts", new=AsyncMock(return_value=expected)) as mock_list:
        assert await list_server_timeouts(ctx=ctx, extra="   ") == expected

    mock_list.assert_awaited_once_with(server_id=111, curr_time=NOW)


async def test_timeout_mutations_notify_rotation_hooks_with_server_scope() -> None:
    from services.rotation_hooks import register_rotation_hook_listeners

    events: list[tuple[int, int | None]] = []
    register_rotation_hook_listeners(on_user_updated=lambda uid, sid: events.append((uid, sid)))

    ctx = GuildContext(guild_id=111, curr_time=NOW)
    saved = make_user_timeout(
        server_id=111,
        user_id=TARGET_ID,
        moderator_id=ADMIN_ID,
        expires_at=NOW + timedelta(minutes=15),
    )

    with pytest.raises(TimeoutServiceError):
        await apply_user_timeout(ctx=ctx, moderator=ADMIN_ID, target=TARGET_ID, raw_duration="10s")
    assert events == []

    with patch("services.timeout.actions.update_user_timeout", new=AsyncMock(return_value=saved)):
        await apply_user_timeout(ctx=ctx, moderator=ADMIN_ID, target=TARGET_ID, raw_duration="15m")

    with patch("services.timeout.actions.delete_user_timeout", new=AsyncMock(side_effect=[saved, None])):
        await cancel_timeout_for_user(ctx=ctx, moderator=ADMIN_ID, target=TARGET_ID)
        await cancel_timeout_for_user(ctx=ctx, moderator=ADMIN_ID, target=TARGET_ID)

    assert events == [(TARGET_ID, 111), (TARGET_ID, 111)]
