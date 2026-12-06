import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.constants import EmbedColor, FameSource
from db.models import FameCard, UserFameTotal
from services.context import GuildContext
from services.fame.common import (
    MENTION_DROP_FAME,
    MENTION_RAISE_FAME,
    SLASH_DROP_FAME,
    SLASH_RAISE_FAME,
    FameProfileSummary,
    create_fame_card_safely,
    get_user_fame_summary,
    validate_fame_message,
    validate_fame_target,
)
from services.fame.errors import FameError, FameErrorCode


def test_validate_fame_target():
    validate_fame_target(actor_id=1, target_id=2, target_is_bot=False)
    validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, allow_self=True, action="set")

    with pytest.raises(FameError) as self_exc:
        validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, action="drop")
    assert self_exc.value.code is FameErrorCode.SELF_FAME
    assert self_exc.value.context.action == "drop"

    with pytest.raises(FameError) as bot_exc:
        validate_fame_target(
            actor_id=1,
            target_id=2,
            target_is_bot=True,
            target_is_system=True,
            action="raise",
        )
    assert bot_exc.value.code is FameErrorCode.BOT_TARGET
    assert bot_exc.value.context.action == "raise"
    assert bot_exc.value.context.is_system is False

    with pytest.raises(FameError) as sys_exc:
        validate_fame_target(
            actor_id=1,
            target_id=2,
            target_is_bot=False,
            target_is_system=True,
            action="set",
        )
    assert sys_exc.value.code is FameErrorCode.BOT_TARGET
    assert sys_exc.value.context.action == "set"
    assert sys_exc.value.context.is_system is True


def test_validate_fame_message():
    assert validate_fame_message(message=None) is None
    assert validate_fame_message(message="   \u200b  ") is None
    assert validate_fame_message(message="  nice   carry!  ", max_length=140) == "nice carry!"

    with pytest.raises(FameError) as long_exc:
        validate_fame_message(message="x" * 10, max_length=5)
    assert long_exc.value.code is FameErrorCode.MESSAGE_TOO_LONG
    assert long_exc.value.context.max_length == 5

    with pytest.raises(FameError) as url_exc:
        validate_fame_message(message="join discord.gg/abc", max_length=140)
    assert url_exc.value.code is FameErrorCode.MESSAGE_CONTAINS_URL_OR_INVITE
    assert url_exc.value.context.max_length is None


async def test_create_fame_card_safely_success_and_error_fallback(caplog: pytest.LogCaptureFixture):
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)
    now = datetime.now(UTC)
    card = FameCard(
        card_id="0123456789abcdef0123456789abcdef",
        server_id="111",
        actor_id="222",
        target_ids=["333", "444"],
        action="raise",
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )

    with patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=card)) as mock_create:
        card_id = await create_fame_card_safely(
            ctx=ctx,
            actor_id="222",
            target_ids=["333", "444"],
        )

    assert card_id == "0123456789abcdef0123456789abcdef"
    mock_create.assert_awaited_once_with(
        db=db,
        server_id="111",
        actor_id="222",
        target_ids=["333", "444"],
        action="raise",
    )

    with (
        caplog.at_level(logging.ERROR),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(side_effect=RuntimeError("db error"))),
    ):
        fallback = await create_fame_card_safely(
            ctx=ctx,
            actor_id="222",
            target_ids=["333"],
        )

    assert fallback is None
    assert "Failed to create fame card" in caplog.text


async def test_get_user_fame_summary_loads_profile_and_embed_color():
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)
    profile = UserFameTotal(server_id="111", user_id="333", total_fame=42)

    with (
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock(return_value=profile)) as mock_profile,
        patch(
            "services.fame.common.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ) as mock_color,
    ):
        summary = await get_user_fame_summary(ctx=ctx, user=333)

    assert summary == FameProfileSummary(total_fame=42, embed_color=EmbedColor.BLURPLE.hex_value)
    mock_profile.assert_awaited_once_with(db=db, server_id="111", user_id="333")
    mock_color.assert_awaited_once_with(db=db, guild_id=111)


def test_fame_action_spec_presets():
    assert SLASH_RAISE_FAME.action == "raise"
    assert SLASH_RAISE_FAME.action_past == "raised"
    assert SLASH_RAISE_FAME.delta == 1
    assert SLASH_RAISE_FAME.source == FameSource.FAME_RAISE_COMMAND
    assert SLASH_RAISE_FAME.include_join_in_button is True

    assert SLASH_DROP_FAME.action == "drop"
    assert SLASH_DROP_FAME.action_past == "dropped"
    assert SLASH_DROP_FAME.delta == -1
    assert SLASH_DROP_FAME.source == FameSource.FAME_DROP_COMMAND
    assert SLASH_DROP_FAME.include_join_in_button is False

    assert MENTION_RAISE_FAME.action == "raise"
    assert MENTION_RAISE_FAME.source == FameSource.FAME_MENTION_COMMAND
    assert MENTION_RAISE_FAME.include_join_in_button is True

    assert MENTION_DROP_FAME.action == "drop"
    assert MENTION_DROP_FAME.source == FameSource.DEFAME_MENTION_COMMAND
    assert MENTION_DROP_FAME.include_join_in_button is False
