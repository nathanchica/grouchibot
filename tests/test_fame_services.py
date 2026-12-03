from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from cogs._admin import AdminMentionCog
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor, FameSource
from db.errors import DuplicateRecordError, is_database_error
from db.models import FameCard, ServerConfig
from services.common import authorize_server_admin, get_embed_color
from services.errors import AdminPermissionError, ServiceError
from services.fame.actions import (
    GiveFameClickContext,
    adjust_user_fame,
    execute_give_fame_button_click,
    prepare_give_fame_button_click,
    set_user_fame_as_admin,
)
from services.fame.common import (
    get_user_fame_summary,
    validate_fame_message,
    validate_fame_target,
)
from services.fame.errors import (
    AlreadyGaveFameButtonError,
    BotTargetError,
    DuplicateFameActionError,
    FameParseError,
    InvalidFameMessageError,
    SelfFameError,
)
from services.fame.mentions import MentionFameCheckResult, execute_mention_fame_check
from utils.documentation import CommandDoc
from views.fame.formatting import (
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_check_embed,
    format_fame_error_message,
)

TEST_CARD_ID = "0123456789abcdef0123456789abcdef"


def _make_member(*, user_id: int, display_name: str, roles: list[int] | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.display_name = display_name
    member.mention = f"<@{user_id}>"
    member.display_avatar = MagicMock()
    member.display_avatar.url = f"https://example.com/avatar_{user_id}.png"
    member.roles = [MagicMock(id=role_id) for role_id in (roles or [])]
    member.guild_permissions = discord.Permissions.none()
    return member


def test_validate_fame_target_and_error_formatting():
    with pytest.raises(SelfFameError) as self_exc:
        validate_fame_target(actor_id=1, target_id=1, target_is_bot=False)
    assert self_exc.value.action == "raise"
    assert not is_database_error(exc=self_exc.value)
    assert format_fame_error_message(error=self_exc.value) == "You cannot raise your own fame!"

    validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, allow_self=True, action="set")

    with pytest.raises(BotTargetError) as bot_exc:
        validate_fame_target(actor_id=1, target_id=2, target_is_bot=True, action="drop")
    assert format_fame_error_message(error=bot_exc.value) == "You cannot drop fame for a bot!"

    with pytest.raises(BotTargetError) as system_exc:
        validate_fame_target(actor_id=1, target_id=2, target_is_bot=False, target_is_system=True, action="raise")
    assert format_fame_error_message(error=system_exc.value) == "You cannot raise fame for a system account!"

    validate_fame_target(actor_id=1, target_id=2, target_is_bot=False)
    assert format_fame_error_message(error=AlreadyGaveFameButtonError()) == (
        "You already gave fame when running this command!"
    )


async def test_get_embed_color_and_summary():
    mock_db = MagicMock()
    assert await get_embed_color(db=mock_db, guild_id=None) == DEFAULT_EMBED_COLOR.hex_value

    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])
    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)):
        assert await get_embed_color(db=mock_db, guild_id=111) == EmbedColor.GOLD.hex_value
    with patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("boom"))):
        assert await get_embed_color(db=mock_db, guild_id=111) == DEFAULT_EMBED_COLOR.hex_value

    # AdminMentionCog._reply_group_usage fetches server config once and uses its embed color
    bot = MagicMock(spec=commands.Bot)
    bot.db = mock_db
    bot.user = MagicMock(display_name="grouchibot")
    admin_cog = AdminMentionCog(bot)
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = MagicMock(spec=discord.Guild, id=111, me=None)
    ctx.author = _make_member(user_id=222, display_name="Admin", roles=[999])
    ctx.reply = AsyncMock()
    doc = CommandDoc(name="cfg", summary="Configure")
    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)) as mock_get_cfg:
        await admin_cog._reply_group_usage(context=ctx, doc=doc, command_path="cfg")
    mock_get_cfg.assert_awaited_once_with(db=mock_db, server_id="111")
    assert ctx.reply.await_args.kwargs["embed"].color.value == EmbedColor.GOLD.hex_value

    with (
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock(return_value=MagicMock(total_fame=42))),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        summary = await get_user_fame_summary(db=mock_db, guild_id=111, user_id=222)

    assert summary.total_fame == 42
    assert summary.embed_color == DEFAULT_EMBED_COLOR.hex_value


async def test_adjust_user_fame_raise_vs_drop_and_domain_error_translation():
    mock_db = MagicMock()
    card = FameCard(
        card_id=TEST_CARD_ID,
        server_id="111",
        actor_id="222",
        target_ids=["333"],
        action="raise",
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    config = ServerConfig(server_id="111", embed_color=EmbedColor.PINK)

    with pytest.raises(SelfFameError) as self_exc:
        await adjust_user_fame(
            db=mock_db,
            guild_id=111,
            actor_id=222,
            target_id=222,
            delta=1,
            action="raise",
            source=FameSource.FAME_RAISE_COMMAND,
        )
    assert self_exc.value.action == "raise"

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock(side_effect=DuplicateRecordError("dup"))),
        pytest.raises(DuplicateFameActionError) as dup_exc,
    ):
        await adjust_user_fame(
            db=mock_db,
            guild_id=111,
            actor_id=222,
            target_id=333,
            delta=1,
            action="raise",
            source=FameSource.FAME_RAISE_COMMAND,
        )
    assert dup_exc.value.source == FameSource.FAME_RAISE_COMMAND
    assert dup_exc.value.target_ids == ("333",)

    with (
        patch("services.fame.actions.modify_user_fame", new=AsyncMock(return_value={"333": 7})),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.common.create_fame_card_record", new=AsyncMock(return_value=card)) as mock_create_card,
    ):
        raise_result = await adjust_user_fame(
            db=mock_db,
            guild_id=111,
            actor_id=222,
            target_id=333,
            delta=1,
            action="raise",
            source=FameSource.FAME_RAISE_COMMAND,
        )
        drop_result = await adjust_user_fame(
            db=mock_db,
            guild_id=111,
            actor_id=222,
            target_id=333,
            delta=-1,
            action="drop",
            source=FameSource.FAME_DROP_COMMAND,
        )

    assert raise_result.new_totals == {"333": 7}
    assert raise_result.embed_color == EmbedColor.PINK.hex_value
    assert raise_result.card_id == TEST_CARD_ID
    assert drop_result.card_id is None
    mock_create_card.assert_awaited_once()


async def test_authorize_server_admin():
    mock_db = MagicMock()
    non_admin = _make_member(user_id=222, display_name="User", roles=[])
    admin = _make_member(user_id=222, display_name="Admin", roles=[999])
    config = ServerConfig(server_id="111", admin_role_ids=["999"], embed_color=EmbedColor.PURPLE)

    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)):
        with pytest.raises(AdminPermissionError) as exc_info:
            await authorize_server_admin(db=mock_db, guild_id=111, user=non_admin)
        assert isinstance(exc_info.value, ServiceError)
        assert not is_database_error(exc=exc_info.value)

        loaded = await authorize_server_admin(db=mock_db, guild_id=111, user=admin)
        assert loaded == config


async def test_set_user_fame_as_admin_auth_and_update():
    mock_db = MagicMock()
    non_admin = _make_member(user_id=222, display_name="User", roles=[])
    admin = _make_member(user_id=222, display_name="Admin", roles=[999])
    config = ServerConfig(server_id="111", admin_role_ids=["999"], embed_color=EmbedColor.PURPLE)

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock()) as mock_set,
    ):
        with pytest.raises(AdminPermissionError):
            await set_user_fame_as_admin(
                db=mock_db,
                guild_id=111,
                actor=non_admin,
                target_id=333,
                new_fame=10,
            )
        mock_set.assert_not_awaited()

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.actions.execute_set_user_fame_as_admin", new=AsyncMock(return_value={"333": 99})),
    ):
        allowed = await set_user_fame_as_admin(
            db=mock_db,
            guild_id=111,
            actor=admin,
            target_id=333,
            new_fame=99,
        )

    assert allowed.new_total == 99
    assert allowed.embed_color == EmbedColor.PURPLE.hex_value


async def test_give_fame_button_preparation_and_execution_errors():
    now = datetime.now(UTC)
    with patch("services.fame.actions.fetch_active_timeout", new=AsyncMock(return_value=None)):
        missing_db_prep = await prepare_give_fame_button_click(
            db=None,
            card_id=TEST_CARD_ID,
            guild_id=111,
            user_id=444,
            message_id=555,
            message_created_at=now,
        )
    assert missing_db_prep.status == "error"

    single_card = FameCard(
        card_id=TEST_CARD_ID,
        server_id="111",
        actor_id="222",
        target_ids=["333"],
        action="raise",
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    with (
        patch("services.fame.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=single_card)),
    ):
        actor_prep = await prepare_give_fame_button_click(
            db=MagicMock(),
            card_id=TEST_CARD_ID,
            guild_id=111,
            user_id=222,
            message_id=555,
            message_created_at=now,
        )
        self_prep = await prepare_give_fame_button_click(
            db=MagicMock(),
            card_id=TEST_CARD_ID,
            guild_id=111,
            user_id=333,
            message_id=555,
            message_created_at=now,
        )
    assert actor_prep.status == "rejected"
    assert isinstance(actor_prep.error, AlreadyGaveFameButtonError)
    assert self_prep.status == "rejected"
    assert isinstance(self_prep.error, SelfFameError)

    party_card = FameCard(
        card_id=TEST_CARD_ID,
        server_id="111",
        actor_id="222",
        target_ids=["333", "444"],
        action="raise",
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    with (
        patch("services.fame.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.get_fame_card_record", new=AsyncMock(return_value=party_card)),
    ):
        ready_prep = await prepare_give_fame_button_click(
            db=MagicMock(),
            card_id=TEST_CARD_ID,
            guild_id=111,
            user_id=444,
            message_id=555,
            message_created_at=now,
        )

    assert ready_prep.status == "ready"
    assert ready_prep.context is not None
    assert ready_prep.context.eligible_target_ids == ("333",)
    assert ready_prep.context.source == FameSource.GIVE_FAME_BUTTON

    click = GiveFameClickContext(
        server_id="111",
        giver_id="444",
        eligible_target_ids=("333",),
        action="raise",
        delta=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id="555",
    )
    with (
        patch("services.fame.actions.modify_users_fame", new=AsyncMock(side_effect=DuplicateRecordError("dup"))),
        pytest.raises(DuplicateFameActionError) as dup_exc,
    ):
        await execute_give_fame_button_click(db=MagicMock(), click=click)
    assert format_fame_error_message(error=dup_exc.value) == (
        "You have already used this button to give fame to <@333>!"
    )


def test_fame_embed_builders():
    actor = _make_member(user_id=222, display_name="Alice")
    target = _make_member(user_id=333, display_name="Bob")

    action_embed = build_fame_action_embed(
        actor=actor,
        target=target,
        action_past="set",
        new_total=15,
        embed_color=EmbedColor.BLUE.hex_value,
    )
    assert action_embed.color.value == EmbedColor.BLUE.hex_value
    assert "<@222> has set <@333>'s level of fame!" in action_embed.description
    assert "**Bob**'s fame level is now `15`." in action_embed.description
    assert action_embed.thumbnail.url == target.display_avatar.url

    check_embed = build_fame_check_embed(
        target=target,
        total_fame=15,
        embed_color=EmbedColor.GREEN.hex_value,
    )
    assert check_embed.title == "Bob"
    assert check_embed.url == "https://discord.com/users/333"
    assert check_embed.color.value == EmbedColor.GREEN.hex_value
    assert check_embed.fields[0].value == "`15`"

    board_embed = build_fame_board_embed(embed_color=EmbedColor.RED.hex_value)
    assert board_embed.color.value == EmbedColor.RED.hex_value
    assert "Aqua Fame Report" in board_embed.title


async def test_execute_mention_fame_check_outcomes():
    target_id = 333000000000000003
    target = _make_member(user_id=target_id, display_name="Bob")
    guild = MagicMock(spec=discord.Guild, id=111)
    guild.get_member = MagicMock(return_value=target)

    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    ctx.author = _make_member(user_id=222000000000000002, display_name="Alice")
    ctx.message = MagicMock(spec=discord.Message, mentions=[target])
    ctx.bot = MagicMock(spec=commands.Bot)

    # Validation error (missing mention)
    invalid = await execute_mention_fame_check(db=MagicMock(), context=ctx, args=None)
    assert invalid.status == "rejected"
    assert isinstance(invalid.error, FameParseError)
    assert invalid.error.reason == "missing_check_target"
    assert format_fame_error_message(error=invalid.error) == (
        "Please mention a user to check (Usage: `fame check @user`)."
    )

    # validate_fame_message and error formatting edge cases
    assert validate_fame_message(message="  nice carry  ", max_length=140) == "nice carry"
    with pytest.raises(InvalidFameMessageError) as long_msg_exc:
        validate_fame_message(message="x" * 10, max_length=5)
    assert format_fame_error_message(error=long_msg_exc.value) == "Message must be 5 characters or fewer."

    with pytest.raises(ValueError, match="max_targets is required"):
        format_fame_error_message(error=FameParseError(reason="too_many_targets", action="raise"))

    with pytest.raises(ValueError, match="Unsupported fame parse error reason"):
        format_fame_error_message(error=FameParseError(reason="bad_reason"))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Unsupported fame message error reason"):
        format_fame_error_message(
            error=InvalidFameMessageError(reason="bad_reason", max_length=140),  # type: ignore[arg-type]
        )

    # Unavailable database
    missing_db = await execute_mention_fame_check(db=None, context=ctx, args=f"<@{target_id}>")
    assert missing_db == MentionFameCheckResult(status="error")

    # Non-database exception returns error status cleanly
    with patch("services.fame.mentions.get_user_fame_summary", new=AsyncMock(side_effect=RuntimeError("boom"))):
        unexpected_err = await execute_mention_fame_check(db=MagicMock(), context=ctx, args=f"<@{target_id}>")
    assert unexpected_err == MentionFameCheckResult(status="error")

    # Database errors propagate for global handling
    with (
        patch(
            "services.fame.mentions.get_user_fame_summary",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await execute_mention_fame_check(db=MagicMock(), context=ctx, args=f"<@{target_id}>")

    # Success returns target and summary
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE)
    with (
        patch("services.fame.common.get_user_fame_profile", new=AsyncMock(return_value=MagicMock(total_fame=17))),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        success = await execute_mention_fame_check(db=MagicMock(), context=ctx, args=f"<@{target_id}>")
    assert success.status == "success"
    assert success.target is target
    assert success.summary is not None
    assert success.summary.total_fame == 17
    assert success.summary.embed_color == EmbedColor.BLURPLE.hex_value
