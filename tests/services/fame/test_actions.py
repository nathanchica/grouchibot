from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from db.constants import EmbedColor, FameSource
from db.models import ServerConfig
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.fame.actions import (
    AdminSetFameResult,
    FameActionResult,
    adjust_user_fame,
    set_user_fame_as_admin,
)
from services.fame.common import SLASH_DROP_FAME, SLASH_RAISE_FAME, ResolvedFameReactionEmoji
from services.fame.errors import FameError, FameErrorCode


async def test_adjust_user_fame_raise_drop_self_and_duplicate():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    ctx = GuildContext(db=None, guild_id=111, now=now)

    with (
        patch("services.fame.actions.pg_increment_users_fame", new=AsyncMock()) as mock_inc,
        pytest.raises(FameError) as self_exc,
    ):
        await adjust_user_fame(
            ctx=ctx,
            actor=222,
            target=222,
            spec=SLASH_RAISE_FAME,
        )
    assert self_exc.value.code is FameErrorCode.SELF_FAME
    assert self_exc.value.context.action == "raise"
    mock_inc.assert_not_awaited()

    with (
        patch(
            "services.fame.actions.pg_increment_users_fame", new=AsyncMock(side_effect=PgDuplicateRecordError("dup"))
        ),
        pytest.raises(FameError) as dup_exc,
    ):
        await adjust_user_fame(
            ctx=ctx,
            actor=222,
            target=333,
            spec=SLASH_RAISE_FAME,
        )
    assert dup_exc.value.code is FameErrorCode.DUPLICATE_ACTION
    assert dup_exc.value.context.source == FameSource.FAME_RAISE_COMMAND
    assert dup_exc.value.context.target_ids == ("333",)

    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")
    with (
        patch("services.fame.actions.pg_increment_users_fame", new=AsyncMock(return_value={333: 7})) as mock_inc,
        patch("services.fame.actions.pg_decrement_users_fame", new=AsyncMock(return_value={333: 6})) as mock_dec,
        patch("services.fame.actions.resolve_fame_join_emoji", new=AsyncMock(return_value=join_emoji)) as mock_emoji,
    ):
        raise_res = await adjust_user_fame(
            ctx=ctx,
            actor=222,
            target=333,
            spec=SLASH_RAISE_FAME,
        )
        drop_res = await adjust_user_fame(
            ctx=ctx,
            actor=222,
            target=333,
            spec=SLASH_DROP_FAME,
        )

    assert raise_res == FameActionResult(new_totals={"333": 7}, join_emoji=join_emoji)
    assert drop_res == FameActionResult(new_totals={"333": 6}, join_emoji=None)
    mock_emoji.assert_awaited_once_with(ctx=ctx)
    mock_inc.assert_awaited_once_with(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_RAISE_COMMAND.value,
        curr_time=now,
        amount=1,
    )
    mock_dec.assert_awaited_once_with(
        server_id=111,
        giver_id=222,
        receiver_ids=[333],
        source=FameSource.FAME_DROP_COMMAND.value,
        curr_time=now,
        amount=1,
    )


async def test_set_user_fame_as_admin_authorizes_and_sets():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    ctx = GuildContext(db=None, guild_id=111, now=now)
    actor = MagicMock(spec=discord.Member)
    actor.id = 222
    config = ServerConfig(server_id="111", embed_color=EmbedColor.PURPLE, admin_role_ids=["999"])

    with (
        patch("services.fame.actions.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())),
        patch("services.fame.actions.pg_set_users_fame", new=AsyncMock()) as mock_set,
        pytest.raises(AdminPermissionError),
    ):
        await set_user_fame_as_admin(ctx=ctx, actor=actor, target=333, new_fame=10)
    mock_set.assert_not_awaited()

    with (
        patch("services.fame.actions.authorize_server_admin", new=AsyncMock(return_value=config)) as mock_auth,
        patch(
            "services.fame.actions.pg_set_users_fame",
            new=AsyncMock(return_value={333: 99}),
        ) as mock_set,
    ):
        result = await set_user_fame_as_admin(ctx=ctx, actor=actor, target=333, new_fame=99)

    assert result == AdminSetFameResult(new_total=99, embed_color=EmbedColor.PURPLE.hex_value)
    mock_auth.assert_awaited_once_with(db=None, guild_id=111, user=actor, use_postgres=True)
    mock_set.assert_awaited_once_with(
        server_id=111,
        giver_id=222,
        fame_by_user_id={333: 99},
        source="fame_set_command",
        curr_time=now,
    )
