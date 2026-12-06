import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import DEFAULT_FAME_CARD_TTL, EmbedColor, FameSource
from db.errors import DuplicateRecordError, ServerConfigLookupError, TimeoutLookupError
from db.models import FameCard, ServerConfig
from services.common import UserRestriction
from services.context import GuildContext
from services.errors import AdminPermissionError, RestrictionVerificationError
from services.fame.actions import (
    AdminSetFameResult,
    FameActionResult,
    GiveFameButtonResult,
    GiveFameClickContext,
    adjust_user_fame,
    execute_give_fame_button_click,
    prepare_give_fame_button_click,
    set_user_fame_as_admin,
)
from services.fame.common import SLASH_DROP_FAME, SLASH_RAISE_FAME
from services.fame.errors import FameError, FameErrorCode

TEST_CARD_ID = "0123456789abcdef0123456789abcdef"


def _make_fame_card(
    *,
    server_id: str = "111",
    actor_id: str = "222",
    target_ids: list[str] | None = None,
) -> FameCard:
    now = datetime.now(UTC)
    return FameCard(
        card_id=TEST_CARD_ID,
        server_id=server_id,
        actor_id=actor_id,
        target_ids=target_ids if target_ids is not None else ["333"],
        action="raise",
        created_at=now,
        expires_at=now + DEFAULT_FAME_CARD_TTL,
    )


async def test_adjust_user_fame_raise_drop_self_and_duplicate():
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock()) as mock_modify,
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
    mock_modify.assert_not_awaited()

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock(side_effect=DuplicateRecordError("dup"))),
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

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock(return_value={"333": 7})) as mock_modify,
        patch("services.fame.actions.get_embed_color", new=AsyncMock(return_value=EmbedColor.PINK.hex_value)),
        patch("services.fame.actions.create_fame_card_safely", new=AsyncMock(return_value=TEST_CARD_ID)) as mock_card,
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

    assert raise_res == FameActionResult(
        new_totals={"333": 7},
        embed_color=EmbedColor.PINK.hex_value,
        card_id=TEST_CARD_ID,
    )
    assert drop_res == FameActionResult(
        new_totals={"333": 7},
        embed_color=EmbedColor.PINK.hex_value,
        card_id=None,
    )
    mock_card.assert_awaited_once_with(
        ctx=ctx,
        actor_id="222",
        target_ids=["333"],
    )
    assert mock_modify.await_count == 2


async def test_set_user_fame_as_admin_authorizes_and_sets():
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)
    actor = MagicMock(spec=discord.Member)
    actor.id = 222
    config = ServerConfig(server_id="111", embed_color=EmbedColor.PURPLE, admin_role_ids=["999"])

    with (
        patch("services.fame.actions.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_exec,
        pytest.raises(AdminPermissionError),
    ):
        await set_user_fame_as_admin(ctx=ctx, actor=actor, target=333, new_fame=10)
    mock_exec.assert_not_awaited()

    with (
        patch("services.fame.actions.authorize_server_admin", new=AsyncMock(return_value=config)) as mock_auth,
        patch(
            "services.fame.actions.execute_set_user_fame_as_admin",
            new=AsyncMock(return_value={"333": 99}),
        ) as mock_exec,
    ):
        result = await set_user_fame_as_admin(ctx=ctx, actor=actor, target=333, new_fame=99)

    assert result == AdminSetFameResult(new_total=99, embed_color=EmbedColor.PURPLE.hex_value)
    mock_auth.assert_awaited_once_with(db=db, guild_id=111, user=actor)
    mock_exec.assert_awaited_once_with(
        db=db,
        server_id="111",
        setter_id="222",
        target_id="333",
        new_fame=99,
    )


async def test_prepare_give_fame_button_click_handles_timeout_ttl_and_card_errors(caplog: pytest.LogCaptureFixture):
    now = datetime.now(UTC)
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)

    for lookup_err in (
        TimeoutLookupError("err"),
        ServerConfigLookupError("cfg err"),
        RestrictionVerificationError("fetch failed"),
    ):
        with patch("services.fame.actions.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            err_prep = await prepare_give_fame_button_click(
                ctx=ctx,
                card_id=TEST_CARD_ID,
                user=444,
                message_id=555,
                message_created_at=now,
            )
        assert err_prep.status == "error"

    expires = now + timedelta(minutes=10)
    timeout_restriction = UserRestriction.timeout(expires_at=expires)
    with patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=timeout_restriction)):
        to_prep = await prepare_give_fame_button_click(
            ctx=ctx,
            card_id=TEST_CARD_ID,
            user=444,
            message_id=555,
            message_created_at=now,
        )
    assert to_prep.status == "restricted"
    assert to_prep.restriction == timeout_restriction

    blocked_restriction = UserRestriction.blocked_role()
    with patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)):
        blocked_prep = await prepare_give_fame_button_click(
            ctx=ctx,
            card_id=TEST_CARD_ID,
            user=444,
            message_id=555,
            message_created_at=now,
        )
    assert blocked_prep.status == "restricted"
    assert blocked_prep.restriction == blocked_restriction

    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock()) as mock_get_card,
    ):
        expired_ttl = await prepare_give_fame_button_click(
            ctx=ctx,
            card_id=TEST_CARD_ID,
            user=444,
            message_id=555,
            message_created_at=now - DEFAULT_FAME_CARD_TTL - timedelta(seconds=1),
        )
    assert expired_ttl.status == "expired"
    mock_get_card.assert_not_awaited()

    future_created = now + timedelta(days=365)
    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock()) as mock_get_card,
    ):
        ctx_now_expired = await prepare_give_fame_button_click(
            ctx=ctx.with_now(now=future_created + DEFAULT_FAME_CARD_TTL),
            card_id=TEST_CARD_ID,
            user=444,
            message_id=555,
            message_created_at=future_created,
        )
    assert ctx_now_expired.status == "expired"
    mock_get_card.assert_not_awaited()

    past_created = now - timedelta(days=365)
    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=None)) as mock_get_card,
    ):
        ctx_now_not_expired = await prepare_give_fame_button_click(
            ctx=ctx.with_now(now=past_created + timedelta(minutes=5)),
            card_id=TEST_CARD_ID,
            user=444,
            message_id=555,
            message_created_at=past_created,
        )
    assert ctx_now_not_expired.status == "expired"
    mock_get_card.assert_awaited_once_with(db=db, card_id=TEST_CARD_ID)

    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "services.fame.actions.get_fame_card_record",
            new=AsyncMock(
                side_effect=[
                    RuntimeError("db failure"),
                    None,
                    _make_fame_card(server_id="999"),
                    MagicMock(server_id="111", action="drop"),
                ]
            ),
        ),
    ):
        db_err = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=444, message_id=555, message_created_at=now
        )
        missing_card = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=444, message_id=555, message_created_at=now
        )
        wrong_server = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=444, message_id=555, message_created_at=now
        )
        bad_action = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=444, message_id=555, message_created_at=None
        )

    assert db_err.status == "error"
    assert missing_card.status == "expired"
    assert wrong_server.status == "error"
    assert bad_action.status == "error"
    assert "server mismatch" in caplog.text
    assert "Unsupported action 'drop'" in caplog.text


async def test_prepare_give_fame_button_click_eligibility_and_ready_context():
    now = datetime.now(UTC)
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)
    single_card = _make_fame_card(actor_id="222", target_ids=["333"])
    party_card = _make_fame_card(actor_id="222", target_ids=["222", "333", "444"])

    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=single_card)),
    ):
        actor_prep = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=222, message_id=555, message_created_at=now
        )
        self_prep = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=333, message_id=555, message_created_at=now
        )

    assert actor_prep.status == "rejected"
    assert isinstance(actor_prep.error, FameError)
    assert actor_prep.error.code is FameErrorCode.ALREADY_GAVE_BUTTON
    assert self_prep.status == "rejected"
    assert isinstance(self_prep.error, FameError)
    assert self_prep.error.code is FameErrorCode.SELF_FAME

    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=party_card)),
    ):
        target_prep = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=333, message_id=555, message_created_at=now
        )
        bystander_prep = await prepare_give_fame_button_click(
            ctx=ctx, card_id=TEST_CARD_ID, user=666, message_id=555, message_created_at=now
        )

    assert target_prep.status == "ready"
    assert target_prep.context == GiveFameClickContext(
        server_id="111",
        giver_id="333",
        eligible_target_ids=("222", "444"),
        action="raise",
        delta=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="555",
    )
    assert bystander_prep.status == "ready"
    assert bystander_prep.context is not None
    assert bystander_prep.context.eligible_target_ids == ("222", "333", "444")


async def test_execute_give_fame_button_click_guards_self_translates_duplicate_and_succeeds():
    db = MagicMock()

    self_click = GiveFameClickContext(
        server_id="111",
        giver_id="333",
        eligible_target_ids=("333", "444"),
        action="raise",
        delta=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="555",
    )
    with (
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
        pytest.raises(FameError) as self_exc,
    ):
        await execute_give_fame_button_click(db=db, click=self_click)
    assert self_exc.value.code is FameErrorCode.SELF_FAME
    mock_modify.assert_not_awaited()

    click = GiveFameClickContext(
        server_id="111",
        giver_id="555",
        eligible_target_ids=("333", "444"),
        action="raise",
        delta=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="777",
    )
    with (
        patch("services.fame.actions.modify_users_fame", new=AsyncMock(side_effect=DuplicateRecordError("dup"))),
        pytest.raises(FameError) as dup_exc,
    ):
        await execute_give_fame_button_click(db=db, click=click)
    assert dup_exc.value.code is FameErrorCode.DUPLICATE_ACTION
    assert dup_exc.value.context.source == FameSource.GIVE_FAME_BUTTON
    assert dup_exc.value.context.target_ids == ("333", "444")

    with patch("services.fame.actions.modify_users_fame", new=AsyncMock(return_value={"333": 2, "444": 3})) as mock_mod:
        res = await execute_give_fame_button_click(db=db, click=click)
    assert res == GiveFameButtonResult(eligible_target_ids=("333", "444"), action_past="raised")
    mock_mod.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id="555",
        receiver_ids=["333", "444"],
        amount=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="777",
    )

    drop_click = GiveFameClickContext(
        server_id="111",
        giver_id="555",
        eligible_target_ids=("333",),
        action="drop",
        delta=-1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="778",
    )
    with patch("services.fame.actions.modify_users_fame", new=AsyncMock(return_value={"333": 1})):
        drop_res = await execute_give_fame_button_click(db=db, click=drop_click)
    assert drop_res == GiveFameButtonResult(eligible_target_ids=("333",), action_past="dropped")
