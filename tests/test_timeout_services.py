from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from db.errors import is_database_error
from db.models import UserTimeout
from services.errors import ServiceError
from services.timeout.actions import (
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
    TimeoutServiceError,
    TimeoutUsageError,
    TimeoutUserNotFoundError,
)
from services.timeout.parser import split_first_token
from views.common import format_timeout_notice
from views.timeout.formatting import (
    build_timeout_list_embed,
    format_timeout_applied_message,
    format_timeout_canceled_message,
    format_timeout_error_message,
    format_timeout_not_active_message,
)

ADMIN_ID = 222000000000000001
TARGET_ID = 333000000000000002


def _make_context(*, guild_id: int | None = 111000000000000001, author_id: int = ADMIN_ID) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = MagicMock(spec=discord.Guild, id=guild_id) if guild_id is not None else None
    ctx.author = MagicMock(spec=discord.Member, id=author_id)
    return ctx


def test_split_first_token_and_get_expires_at():
    assert split_first_token(raw_text="   ") == ("", "")
    assert split_first_token(raw_text="<@12345>   15mins ") == ("<@12345>", "15mins")
    assert split_first_token(raw_text='"Jake Smith" 1h 30m') == ("Jake Smith", "1h 30m")

    with pytest.raises(TimeoutQuoteError) as quote_exc:
        split_first_token(raw_text='"unclosed quote 15m')
    assert isinstance(quote_exc.value, ValueError)
    assert isinstance(quote_exc.value, TimeoutServiceError)
    assert isinstance(quote_exc.value, ServiceError)
    assert not is_database_error(exc=quote_exc.value)
    assert format_timeout_error_message(error=quote_exc.value) == "Invalid quote formatting in command arguments."

    naive_now = datetime(2026, 12, 1, 10, 0, 5, 123456)
    assert get_expires_at(duration=timedelta(minutes=5), now=naive_now) == datetime(2026, 12, 1, 10, 5, 5, tzinfo=UTC)

    pst_now = datetime(2026, 12, 1, 2, 0, 5, 999999, tzinfo=timezone(timedelta(hours=-8)))
    assert get_expires_at(duration=timedelta(hours=1), now=pst_now) == datetime(2026, 12, 1, 11, 0, 5, tzinfo=UTC)


async def test_apply_user_timeout_and_mention_validation():
    mock_db = MagicMock()

    with pytest.raises(BotTimeoutTargetError) as bot_exc:
        await apply_user_timeout(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            target_is_bot=True,
            raw_duration="15m",
        )
    assert bot_exc.value.is_system is False
    assert format_timeout_error_message(error=bot_exc.value) == "You cannot time out a bot."

    with pytest.raises(BotTimeoutTargetError) as sys_exc:
        await apply_user_timeout(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            target_is_system=True,
            raw_duration="15m",
        )
    assert sys_exc.value.is_system is True

    with pytest.raises(SelfTimeoutError) as self_exc:
        await apply_user_timeout(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=ADMIN_ID,
            raw_duration="15m",
        )
    assert format_timeout_error_message(error=self_exc.value) == "You cannot time out yourself."

    with pytest.raises(InvalidTimeoutDurationError):
        await apply_user_timeout(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            raw_duration="10s",
        )

    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    saved = UserTimeout(server_id="111", user_id=str(TARGET_ID), moderator_id=str(ADMIN_ID), expires_at=expires)
    with patch("services.timeout.actions.set_user_timeout", new=AsyncMock(return_value=saved)) as mock_set:
        result = await apply_user_timeout(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_id=TARGET_ID,
            raw_duration="15m",
        )
    assert result.timeout == saved
    mock_set.assert_awaited_once()
    assert mock_set.await_args.kwargs["server_id"] == "111"
    assert mock_set.await_args.kwargs["user_id"] == str(TARGET_ID)
    assert mock_set.await_args.kwargs["moderator_id"] == str(ADMIN_ID)

    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await apply_mention_timeout(db=mock_db, context=dm_ctx, args=f"<@{TARGET_ID}> 15m")

    ctx = _make_context()
    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutMemberNotFoundError) as subcmd_exc,
    ):
        await apply_mention_timeout(db=mock_db, context=ctx, args="lsit")
    assert format_timeout_error_message(error=subcmd_exc.value) == (
        "Unknown timeout subcommand or member `lsit`. Run `timeout` for usage."
    )

    with (
        patch("services.timeout.actions.resolve_guild_member", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutMemberNotFoundError) as member_exc,
    ):
        await apply_mention_timeout(db=mock_db, context=ctx, args="bad`user 15m")
    assert format_timeout_error_message(error=member_exc.value) == "Could not find server member `bad'user`."


async def test_cancel_and_list_timeout_services():
    mock_db = MagicMock()

    with pytest.raises(SelfTimeoutCancelError) as self_cancel_exc:
        await cancel_timeout_for_user(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_user_id=ADMIN_ID,
        )
    assert format_timeout_error_message(error=self_cancel_exc.value) == "You cannot cancel your own timeout."

    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    removed = UserTimeout(server_id="111", user_id=str(TARGET_ID), moderator_id=str(ADMIN_ID), expires_at=expires)
    with patch("services.timeout.actions.cancel_user_timeout", new=AsyncMock(side_effect=[removed, None])):
        canceled = await cancel_timeout_for_user(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_user_id=TARGET_ID,
        )
        not_active = await cancel_timeout_for_user(
            db=mock_db,
            guild_id=111,
            moderator_id=ADMIN_ID,
            target_user_id=TARGET_ID,
        )
    assert canceled.canceled is True
    assert canceled.timeout == removed
    assert not_active.canceled is False
    assert not_active.timeout is None

    dm_ctx = _make_context(guild_id=None)
    with pytest.raises(ValueError, match=r"context\.guild is required"):
        await cancel_mention_timeout(db=mock_db, context=dm_ctx, target=str(TARGET_ID))

    ctx = _make_context()
    with pytest.raises(MissingCancelTargetError) as missing_exc:
        await cancel_mention_timeout(db=mock_db, context=ctx, target="   ")
    assert "specify the user" in format_timeout_error_message(error=missing_exc.value)

    with pytest.raises(TimeoutUsageError) as cancel_usage_exc:
        await cancel_mention_timeout(db=mock_db, context=ctx, target=f"<@{TARGET_ID}> extra")
    assert format_timeout_error_message(error=cancel_usage_exc.value) == "Usage: `timeout cancel @user`"

    with (
        patch("services.timeout.actions.resolve_user_id", new=AsyncMock(return_value=None)),
        pytest.raises(TimeoutUserNotFoundError) as not_found_exc,
    ):
        await cancel_mention_timeout(db=mock_db, context=ctx, target="nobody")
    assert "Could not find that user" in format_timeout_error_message(error=not_found_exc.value)

    with pytest.raises(TimeoutUsageError) as list_usage_exc:
        await list_server_timeouts(db=mock_db, guild_id=111, extra="stray")
    assert format_timeout_error_message(error=list_usage_exc.value) == "Usage: `timeout list`"

    with patch("services.timeout.actions.list_active_timeouts", new=AsyncMock(return_value=[removed])) as mock_list:
        timeouts = await list_server_timeouts(db=mock_db, guild_id=111)
    assert timeouts == [removed]
    mock_list.assert_awaited_once_with(db=mock_db, server_id="111")


def test_timeout_formatting_and_error_edge_cases():
    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    epoch = int(expires.timestamp())

    assert format_timeout_applied_message(user_id=TARGET_ID, expires_at=expires) == (
        f"<@{TARGET_ID}> has been timed out until <t:{epoch}:F>."
    )
    assert format_timeout_canceled_message(user_id=TARGET_ID) == f"<@{TARGET_ID}>'s timeout has been canceled."
    assert format_timeout_not_active_message(user_id=TARGET_ID) == f"<@{TARGET_ID}> is not currently timed out."
    assert format_timeout_notice(expires_at=expires) == (
        f"You are timed out from using bot commands until <t:{epoch}:F>."
    )

    empty_embed = build_timeout_list_embed(timeouts=[], embed_color=0x123456)
    assert empty_embed.description == "No users are currently timed out."
    assert empty_embed.color.value == 0x123456

    class CustomTimeoutError(TimeoutServiceError):
        pass

    with pytest.raises(TypeError, match="Unsupported timeout error type"):
        format_timeout_error_message(error=CustomTimeoutError("unexpected"))

    with pytest.raises(ValueError, match="Unsupported timeout duration error reason"):
        format_timeout_error_message(error=InvalidTimeoutDurationError(reason="bad_reason"))  # type: ignore[arg-type]
