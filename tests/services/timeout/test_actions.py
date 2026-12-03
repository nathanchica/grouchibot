from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from db.models import UserTimeout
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
from services.timeout.errors import (
    BotTimeoutTargetError,
    InvalidTimeoutDurationError,
    MissingCancelTargetError,
    SelfTimeoutCancelError,
    SelfTimeoutError,
    TimeoutMemberNotFoundError,
    TimeoutQuoteError,
    TimeoutUsageError,
    TimeoutUserNotFoundError,
)

ADMIN_ID = 222000000000000001
TARGET_ID = 333000000000000002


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


def test_get_expires_at_zeroes_microseconds_and_normalizes_utc():
    naive_now = datetime(2026, 12, 1, 10, 0, 5, 123456)
    assert get_expires_at(duration=timedelta(minutes=5), now=naive_now) == datetime(2026, 12, 1, 10, 5, 5, tzinfo=UTC)

    pst_now = datetime(2026, 12, 1, 2, 0, 5, 999999, tzinfo=timezone(timedelta(hours=-8)))
    assert get_expires_at(duration=timedelta(hours=1), now=pst_now) == datetime(2026, 12, 1, 11, 0, 5, tzinfo=UTC)

    fixed_now = datetime(2026, 12, 1, 12, 0, 10, 500000, tzinfo=UTC)
    mock_datetime = MagicMock(wraps=datetime)
    mock_datetime.now.return_value = fixed_now
    with patch("services.timeout.actions.datetime", mock_datetime):
        assert get_expires_at(duration=timedelta(minutes=2)) == datetime(2026, 12, 1, 12, 2, 10, tzinfo=UTC)


async def test_apply_user_timeout_validation_and_persistence():
    db = MagicMock()

    with (
        patch("services.timeout.actions.set_user_timeout", new=AsyncMock()) as mock_set,
        pytest.raises(BotTimeoutTargetError) as bot_exc,
    ):
        await apply_user_timeout(
            db=db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            target_is_bot=True,
            target_is_system=True,
            raw_duration="15m",
        )
    assert bot_exc.value.is_system is False

    with pytest.raises(BotTimeoutTargetError) as sys_exc:
        await apply_user_timeout(
            db=db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            target_is_system=True,
            raw_duration="15m",
        )
    assert sys_exc.value.is_system is True

    with pytest.raises(SelfTimeoutError):
        await apply_user_timeout(
            db=db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=ADMIN_ID,
            raw_duration="15m",
        )

    with pytest.raises(InvalidTimeoutDurationError):
        await apply_user_timeout(
            db=db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            raw_duration="10s",
        )
    mock_set.assert_not_awaited()

    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    saved = UserTimeout(server_id="111", user_id=str(TARGET_ID), moderator_id=str(ADMIN_ID), expires_at=expires)
    with patch("services.timeout.actions.set_user_timeout", new=AsyncMock(return_value=saved)) as mock_set:
        result = await apply_user_timeout(
            db=db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            raw_duration="15m",
        )

    assert result == ApplyTimeoutResult(timeout=saved)
    mock_set.assert_awaited_once()
    kwargs = mock_set.await_args.kwargs
    assert kwargs["db"] is db
    assert kwargs["server_id"] == "111"
    assert kwargs["user_id"] == str(TARGET_ID)
    assert kwargs["moderator_id"] == str(ADMIN_ID)
    assert kwargs["expires_at"].tzinfo == UTC
    assert kwargs["expires_at"].microsecond == 0


async def test_apply_mention_timeout_resolves_member_and_validates():
    db = MagicMock()

    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await apply_mention_timeout(db=db, context=dm_ctx, args=f"<@{TARGET_ID}> 15m")

    ctx = _make_context()
    with pytest.raises(TimeoutQuoteError):
        await apply_mention_timeout(db=db, context=ctx, args='"unclosed quote 15m')

    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutMemberNotFoundError) as subcmd_exc,
    ):
        await apply_mention_timeout(db=db, context=ctx, args="lsit")
    assert subcmd_exc.value.token == "lsit"
    assert subcmd_exc.value.has_duration is False

    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutMemberNotFoundError) as missing_exc,
    ):
        await apply_mention_timeout(db=db, context=ctx, args="missing_user 15m")
    assert missing_exc.value.token == "missing_user"
    assert missing_exc.value.has_duration is True

    bot_member = _make_member(user_id=TARGET_ID, bot=True)
    sys_member = _make_member(user_id=TARGET_ID, system=True)
    with patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(side_effect=[bot_member, sys_member])):
        with pytest.raises(BotTimeoutTargetError) as bot_err:
            await apply_mention_timeout(db=db, context=ctx, args=f"<@{TARGET_ID}> 15m")
        assert bot_err.value.is_system is False

        with pytest.raises(BotTimeoutTargetError) as sys_err:
            await apply_mention_timeout(db=db, context=ctx, args=f"<@{TARGET_ID}> 15m")
        assert sys_err.value.is_system is True

    target_member = _make_member(user_id=TARGET_ID)
    expected_result = ApplyTimeoutResult(
        timeout=UserTimeout(
            server_id=str(ctx.guild.id),
            user_id=str(TARGET_ID),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
        )
    )
    with (
        patch(
            "services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=target_member)
        ) as mock_resolve,
        patch("services.timeout.actions.apply_user_timeout", new=AsyncMock(return_value=expected_result)) as mock_apply,
    ):
        result = await apply_mention_timeout(db=db, context=ctx, args='"Jake Smith" 1h 30m')

    assert result == expected_result
    mock_resolve.assert_awaited_once_with(context=ctx, token="Jake Smith")
    mock_apply.assert_awaited_once_with(
        db=db,
        guild_id=ctx.guild.id,
        moderator_id=ADMIN_ID,
        target_id=TARGET_ID,
        target_is_bot=False,
        target_is_system=False,
        raw_duration="1h 30m",
    )


async def test_cancel_timeout_for_user_and_cancel_mention_timeout():
    db = MagicMock()

    with (
        patch("services.timeout.actions.cancel_user_timeout", new=AsyncMock()) as mock_cancel,
        pytest.raises(SelfTimeoutCancelError),
    ):
        await cancel_timeout_for_user(db=db, guild_id=111, moderator_id=ADMIN_ID, target_user_id=ADMIN_ID)
    mock_cancel.assert_not_awaited()

    removed = UserTimeout(
        server_id="111",
        user_id=str(TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
    )
    with patch(
        "services.timeout.actions.cancel_user_timeout", new=AsyncMock(side_effect=[removed, None])
    ) as mock_cancel:
        canceled = await cancel_timeout_for_user(db=db, guild_id=111, moderator_id=ADMIN_ID, target_user_id=TARGET_ID)
        not_active = await cancel_timeout_for_user(db=db, guild_id=111, moderator_id=ADMIN_ID, target_user_id=TARGET_ID)

    assert canceled == CancelTimeoutResult(user_id=str(TARGET_ID), canceled=True, timeout=removed)
    assert not_active == CancelTimeoutResult(user_id=str(TARGET_ID), canceled=False, timeout=None)

    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await cancel_mention_timeout(db=db, context=dm_ctx, target=str(TARGET_ID))

    ctx = _make_context()
    for missing in (None, "", "   "):
        with pytest.raises(MissingCancelTargetError):
            await cancel_mention_timeout(db=db, context=ctx, target=missing)

    with pytest.raises(TimeoutQuoteError):
        await cancel_mention_timeout(db=db, context=ctx, target='"unclosed')

    with pytest.raises(TimeoutUsageError) as usage_exc:
        await cancel_mention_timeout(db=db, context=ctx, target=f"<@{TARGET_ID}> extra")
    assert usage_exc.value.subcommand == "cancel"

    with (
        patch("services.timeout.actions.resolve_user_id", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutUserNotFoundError),
    ):
        await cancel_mention_timeout(db=db, context=ctx, target="nobody")

    with (
        patch("services.timeout.actions.resolve_user_id", new=AsyncMock(return_value=TARGET_ID)) as mock_resolve,
        patch(
            "services.timeout.actions.cancel_timeout_for_user", new=AsyncMock(return_value=canceled)
        ) as mock_cancel_user,
    ):
        res = await cancel_mention_timeout(db=db, context=ctx, target='"Jake Smith"')

    assert res == canceled
    mock_resolve.assert_awaited_once_with(context=ctx, token="Jake Smith")
    mock_cancel_user.assert_awaited_once_with(
        db=db,
        guild_id=ctx.guild.id,
        moderator_id=ADMIN_ID,
        target_user_id=TARGET_ID,
    )


async def test_list_server_timeouts():
    db = MagicMock()

    with (
        patch("services.timeout.actions.list_active_timeouts", new=AsyncMock()) as mock_list,
        pytest.raises(TimeoutUsageError) as usage_exc,
    ):
        await list_server_timeouts(db=db, guild_id=111, extra="stray")
    assert usage_exc.value.subcommand == "list"
    mock_list.assert_not_awaited()

    expected = [
        UserTimeout(
            server_id="111",
            user_id=str(TARGET_ID),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC),
        )
    ]
    with patch("services.timeout.actions.list_active_timeouts", new=AsyncMock(return_value=expected)) as mock_list:
        assert await list_server_timeouts(db=db, guild_id=111, extra="   ") == expected

    mock_list.assert_awaited_once_with(db=db, server_id="111")
