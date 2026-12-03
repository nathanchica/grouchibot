from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from cogs._admin import AdminMentionCog
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor, FameSource
from db.errors import DuplicateRecordError, is_database_error
from db.fame import FameBoardEntry, FameBoardPage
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
    FameGuildOnlyError,
    FameParseError,
    InvalidFameMessageError,
    SelfFameError,
)
from services.fame.mentions import (
    MentionFameBoardResult,
    MentionFameCheckResult,
    execute_mention_fame_board,
    execute_mention_fame_check,
)
from utils.documentation import CommandDoc
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_board_table_embed,
    build_fame_check_embed,
    format_fame_delta,
    format_fame_error_message,
    format_fame_profile_link,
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


def test_fame_board_table_formatting_and_pagination():
    assert FAME_BOARD_PAGE_SIZE == 25
    assert format_fame_delta(delta=12) == "+12"
    assert format_fame_delta(delta=-3) == "-3"
    assert format_fame_delta(delta=0) == "0"

    assert format_fame_profile_link(user_id="111", display_name="Alice") == "[Alice](https://discord.com/users/111)"
    assert (
        format_fame_profile_link(user_id="222", display_name="[GM] *Bob*\nLead")
        == r"[\[GM\] \*Bob\* Lead](https://discord.com/users/222)"
    )
    assert format_fame_profile_link(user_id="333", display_name="\u200b\u200d") == (
        "[User 333](https://discord.com/users/333)"
    )
    long_link = format_fame_profile_link(user_id="444", display_name="A" * 40, max_length=10)
    assert long_link == "[AAAAAAAAA…](https://discord.com/users/444)"
    assert format_fame_profile_link(user_id="555", display_name="Long", max_length=1) == (
        "[…](https://discord.com/users/555)"
    )
    with pytest.raises(ValueError, match="max_length must be positive"):
        format_fame_profile_link(user_id="111", display_name="Alice", max_length=0)

    # Empty state (with and without guild author header)
    guild_with_icon = MagicMock(spec=discord.Guild, name="Aqua Guild")
    guild_with_icon.name = "  Aqua Guild  "
    guild_with_icon.icon = MagicMock(url="https://cdn.discordapp.com/icons/111/abc.png")
    empty_embed = build_fame_board_table_embed(
        entries=[],
        embed_color=EmbedColor.TEAL.hex_value,
        guild=guild_with_icon,
    )
    assert empty_embed.title is None
    assert empty_embed.description == "No fame has been recorded in this server yet."
    assert empty_embed.color.value == EmbedColor.TEAL.hex_value
    assert empty_embed.author.name == "Fame Board for Aqua Guild"
    assert empty_embed.author.icon_url == "https://cdn.discordapp.com/icons/111/abc.png"
    assert empty_embed.footer.text is None

    # Singular user footer, 3 inline columns, and guild without icon
    guild_no_icon = MagicMock(spec=discord.Guild)
    guild_no_icon.name = "Plain Guild"
    guild_no_icon.icon = None
    one_embed = build_fame_board_table_embed(
        entries=[FameBoardEntry(user_id="111", total_fame=5, delta_7d=2)],
        display_names={"111": "Alice"},
        embed_color=EmbedColor.GREEN.hex_value,
        guild=guild_no_icon,
    )
    assert one_embed.title is None
    assert one_embed.footer.text == "1 user"
    assert one_embed.description is None
    assert one_embed.author.name == "Fame Board for Plain Guild"
    assert one_embed.author.icon_url is None
    assert [(f.name.rstrip("\u2003\u200b"), f.value, f.inline) for f in one_embed.fields] == [
        ("Name", "[Alice](https://discord.com/users/111)", True),
        ("Fame", "5", True),
        ("Past 7 Days", "+2", True),
    ]
    assert all("\u2003" in field.name and field.name.endswith("\u200b") for field in one_embed.fields)

    # Multi-page rendering, 1024-char field chunking, 16-char truncation, and page clamping
    entries = [
        FameBoardEntry(
            user_id=str(100000000000000000 + idx),
            total_fame=100 - idx,
            delta_7d=(idx % 5) - 2,
        )
        for idx in range(30)
    ]
    names = {entry.user_id: f"PlayerNameLonger{idx:02d}" for idx, entry in enumerate(entries)}
    page1 = build_fame_board_table_embed(entries=entries, display_names=names, embed_color=0x00FFFF, page=-5)
    assert page1.title is None
    assert page1.author.name == "Fame Board"
    assert page1.footer.text == "Page 1 of 2 • 30 users"
    assert page1.description is None
    assert len(page1.fields) % 3 == 0
    assert len(page1.fields) >= 6
    assert all(field.inline for field in page1.fields)
    assert all(len(field.value) <= 1024 for field in page1.fields)
    assert [field.name.rstrip("\u2003\u200b") for field in page1.fields[:6]] == [
        "Name",
        "Fame",
        "Past 7 Days",
        "",
        "",
        "",
    ]
    assert [field.name for field in page1.fields[3:6]] == ["\u200b", "\u200b", "\u200b"]
    all_page1_names = "\n".join(field.value for field in page1.fields[0::3]).splitlines()
    all_page1_fames = "\n".join(field.value for field in page1.fields[1::3]).splitlines()
    all_page1_deltas = "\n".join(field.value for field in page1.fields[2::3]).splitlines()
    assert len(all_page1_names) == 25
    assert all_page1_names[0] == "[PlayerNameLonge…](https://discord.com/users/100000000000000000)"
    assert all_page1_names[24] == "[PlayerNameLonge…](https://discord.com/users/100000000000000024)"
    assert all_page1_fames[0] == "100"
    assert all_page1_fames[24] == "76"
    assert all_page1_deltas[0] == "-2"
    assert all_page1_deltas[24] == "+2"

    page2 = build_fame_board_table_embed(entries=entries, display_names=names, embed_color=0x00FFFF, page=99)
    assert page2.footer.text == "Page 2 of 2 • 30 users"
    assert len(page2.fields) == 3
    page2_names = page2.fields[0].value.splitlines()
    assert len(page2_names) == 5
    assert page2_names[0] == "[PlayerNameLonge…](https://discord.com/users/100000000000000025)"
    assert page2_names[4] == "[PlayerNameLonge…](https://discord.com/users/100000000000000029)"
    assert page2.fields[1].value.splitlines() == ["75", "74", "73", "72", "71"]
    assert page2.fields[2].value.splitlines() == ["-2", "-1", "0", "+1", "+2"]

    with pytest.raises(ValueError, match="page_size must be positive"):
        build_fame_board_table_embed(entries=entries, page_size=0)
    with pytest.raises(ValueError, match="total_count must be non-negative"):
        build_fame_board_table_embed(entries=entries, total_count=-1)

    # Pre-sliced per-page entries + explicit total_count render the same footer and rows
    sliced_page2 = build_fame_board_table_embed(
        entries=entries[25:30],
        display_names=names,
        embed_color=0x00FFFF,
        page=1,
        page_size=25,
        total_count=30,
    )
    assert sliced_page2.footer.text == "Page 2 of 2 • 30 users"
    assert (
        sliced_page2.fields[0].value.splitlines()[0]
        == "[PlayerNameLonge…](https://discord.com/users/100000000000000025)"
    )


async def test_execute_mention_fame_board_outcomes():
    alice = _make_member(user_id=222000000000000002, display_name="Alice")
    bob = _make_member(user_id=333000000000000003, display_name="Bob")
    guild = MagicMock(spec=discord.Guild, id=111)
    guild.get_member = MagicMock(side_effect=lambda uid: {alice.id: alice, bob.id: bob}.get(uid))
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    ctx.author = alice
    ctx.bot = MagicMock(spec=commands.Bot)
    ctx.bot.get_user = MagicMock(return_value=None)
    ctx.bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    dm_ctx = MagicMock(spec=commands.Context)
    dm_ctx.guild = None
    dm_res = await execute_mention_fame_board(db=MagicMock(), context=dm_ctx)
    assert dm_res.status == "rejected"
    assert isinstance(dm_res.error, FameGuildOnlyError)

    with pytest.raises(ValueError, match="page_size must be positive"):
        await execute_mention_fame_board(db=MagicMock(), context=ctx, page_size=0)

    extra_res = await execute_mention_fame_board(db=MagicMock(), context=ctx, extra="unexpected")
    assert extra_res.status == "rejected"
    assert isinstance(extra_res.error, FameParseError)
    assert extra_res.error.reason == "invalid_board_usage"
    assert format_fame_error_message(error=extra_res.error) == "Usage: `fame board`"

    missing_db = await execute_mention_fame_board(db=None, context=ctx)
    assert missing_db == MentionFameBoardResult(status="error")

    with patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(side_effect=RuntimeError("boom"))):
        err_res = await execute_mention_fame_board(db=MagicMock(), context=ctx)
    assert err_res == MentionFameBoardResult(status="error")

    with (
        patch(
            "services.fame.mentions.get_server_fame_board_page",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await execute_mention_fame_board(db=MagicMock(), context=ctx)

    page1 = FameBoardPage(
        entries=(
            FameBoardEntry(user_id=str(alice.id), total_fame=20, delta_7d=5),
            FameBoardEntry(user_id=str(bob.id), total_fame=10, delta_7d=-1),
        ),
        page=0,
        page_size=2,
        total_count=3,
        total_pages=2,
    )
    config = ServerConfig(server_id="111", embed_color=EmbedColor.ORANGE)
    mock_db = MagicMock()
    with (
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(return_value=page1)) as mock_board,
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        success = await execute_mention_fame_board(db=mock_db, context=ctx, extra="   ", page_size=2)

    mock_board.assert_awaited_once_with(db=mock_db, server_id="111", page=0, page_size=2)
    assert success.status == "success"
    assert success.page == page1
    assert success.embed_color == EmbedColor.ORANGE.hex_value
    assert success.display_names == {
        str(alice.id): "Alice",
        str(bob.id): "Bob",
    }
    guild.fetch_member.assert_not_awaited()
