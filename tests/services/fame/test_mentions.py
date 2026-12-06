import asyncio
import io
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import EmbedColor, FameSource
from db.errors import DuplicateRecordError
from db.fame import FameBoardEntry, FameBoardPage
from services.context import GuildContext
from services.errors import CommonErrorCode
from services.fame.common import MENTION_DROP_FAME, MENTION_RAISE_FAME, FameActionSpec, FameProfileSummary
from services.fame.errors import FameError, FameErrorCode
from services.fame.mentions import (
    MentionFameBoardResult,
    MentionFameCheckResult,
    MentionFameResult,
    execute_mention_fame,
    execute_mention_fame_board,
    execute_mention_fame_check,
    prepare_mention_reply_assets,
)
from services.fame.parser import FameCheckParseResult, FameMentionParseResult
from utils.lock import KeyedAsyncLock

ACTOR_ID = 222000000000000001
TARGET_1_ID = 333000000000000001
TARGET_2_ID = 444000000000000002
MSG_ID = 888000000000000001


def _make_member(user_id: int, *, display_name: str | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.system = False
    member.display_name = display_name or f"User{user_id}"
    return member


def _make_context(
    *,
    actor: MagicMock | None = None,
    mentions: list[MagicMock] | None = None,
    in_dm: bool = False,
) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.bot = MagicMock(spec=commands.Bot)
    ctx.author = actor or _make_member(ACTOR_ID, display_name="Alice")
    ctx.guild = None if in_dm else MagicMock(spec=discord.Guild, id=111)
    ctx.message = MagicMock(spec=discord.Message, id=MSG_ID, mentions=mentions or [])
    return ctx


async def test_prepare_mention_reply_assets_single_multi_drop_and_avatar_failure(
    caplog: pytest.LogCaptureFixture,
):
    db = MagicMock()
    ctx = GuildContext(db=db, guild_id=111)
    bob = _make_member(TARGET_1_ID)
    carol = _make_member(TARGET_2_ID)
    avatar_file = discord.File(io.BytesIO(b"png"), filename="fame_avatars.png")

    with (
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch("services.fame.mentions.create_fame_card_safely", new=AsyncMock(return_value="card123")) as mock_card,
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock()) as mock_avatars,
    ):
        color, card_id, file_obj = await prepare_mention_reply_assets(
            ctx=ctx,
            spec=MENTION_RAISE_FAME,
            actor_id=str(ACTOR_ID),
            all_targets=(bob,),
        )
    assert (color, card_id, file_obj) == (EmbedColor.GOLD.hex_value, "card123", None)
    mock_card.assert_awaited_once()
    mock_avatars.assert_not_awaited()

    no_button_raise_spec = FameActionSpec(
        action="raise",
        action_past="raised",
        delta=1,
        source=FameSource.FAME_MENTION_COMMAND,
        include_join_in_button=False,
    )
    with (
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
        patch("services.fame.mentions.create_fame_card_safely", new=AsyncMock()) as mock_card,
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock()) as mock_avatars,
    ):
        color, card_id, file_obj = await prepare_mention_reply_assets(
            ctx=ctx,
            spec=no_button_raise_spec,
            actor_id=str(ACTOR_ID),
            all_targets=(bob,),
        )
    assert (color, card_id, file_obj) == (EmbedColor.GOLD.hex_value, None, None)
    mock_card.assert_not_awaited()
    mock_avatars.assert_not_awaited()

    with (
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=EmbedColor.GREEN.hex_value)),
        patch("services.fame.mentions.create_fame_card_safely", new=AsyncMock()) as mock_card,
        patch(
            "services.fame.mentions.build_group_avatar_file", new=AsyncMock(return_value=avatar_file)
        ) as mock_avatars,
    ):
        color, card_id, file_obj = await prepare_mention_reply_assets(
            ctx=ctx,
            spec=MENTION_DROP_FAME,
            actor_id=str(ACTOR_ID),
            all_targets=(bob, carol),
        )
    assert (color, card_id, file_obj) == (EmbedColor.GREEN.hex_value, None, avatar_file)
    mock_card.assert_not_awaited()
    mock_avatars.assert_awaited_once_with(members=(bob, carol))

    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=0x00FFFF)),
        patch("services.fame.mentions.create_fame_card_safely", new=AsyncMock(return_value="card123")),
        patch("services.fame.mentions.build_group_avatar_file", new=AsyncMock(side_effect=RuntimeError("CDN fail"))),
    ):
        color, card_id, file_obj = await prepare_mention_reply_assets(
            ctx=ctx,
            spec=MENTION_RAISE_FAME,
            actor_id=str(ACTOR_ID),
            all_targets=(bob, carol),
        )
    assert (color, card_id, file_obj) == (0x00FFFF, "card123", None)
    assert "Failed to build group avatar banner in server 111" in caplog.text


async def test_execute_mention_fame_idempotency_usage_validation_and_errors(caplog: pytest.LogCaptureFixture):
    db = MagicMock()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    bob = _make_member(TARGET_1_ID, display_name="Bob")
    ctx = _make_context(mentions=[bob])

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=True)),
        patch("services.fame.mentions.parse_fame_mention_args", new=AsyncMock()) as mock_parse,
    ):
        already = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args=f"<@{TARGET_1_ID}>",
            spec=MENTION_RAISE_FAME,
        )
    assert already == MentionFameResult(status="already_executed")
    mock_parse.assert_not_awaited()

    with patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)):
        bare = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args="   ",
            spec=MENTION_RAISE_FAME,
        )
    assert bare == MentionFameResult(status="show_usage")

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        rejected_parse = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args="Bob",
            spec=MENTION_RAISE_FAME,
        )
    assert rejected_parse.status == "rejected"
    assert isinstance(rejected_parse.error, FameError)
    assert rejected_parse.error.code is FameErrorCode.PARSE_MISSING_TARGETS
    mock_modify.assert_not_awaited()

    # Defensive check if parser were ever to return actor inside targets
    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.mentions.parse_fame_mention_args",
            new=AsyncMock(
                return_value=FameMentionParseResult(targets=(ctx.author,), all_targets=(ctx.author,)),
            ),
        ),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        self_guard = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args=f"<@{ACTOR_ID}>",
            spec=MENTION_RAISE_FAME,
        )
    assert self_guard.status == "rejected"
    assert isinstance(self_guard.error, FameError)
    assert self_guard.error.code is FameErrorCode.SELF_FAME
    mock_modify.assert_not_awaited()

    parsed_ok = FameMentionParseResult(targets=(bob,), all_targets=(bob,))
    for dup_exc in (
        DuplicateRecordError("dup"),
        FameError.duplicate_action(source=FameSource.FAME_MENTION_COMMAND, target_ids=[str(TARGET_1_ID)]),
    ):
        with (
            patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
            patch("services.fame.mentions.parse_fame_mention_args", new=AsyncMock(return_value=parsed_ok)),
            patch("services.fame.mentions.modify_users_fame", new=AsyncMock(side_effect=dup_exc)),
        ):
            dup_res = await execute_mention_fame(
                db=db,
                mention_locks=locks,
                context=ctx,
                args=f"<@{TARGET_1_ID}>",
                spec=MENTION_RAISE_FAME,
            )
        assert dup_res == MentionFameResult(status="already_executed")

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.parse_fame_mention_args", new=AsyncMock(return_value=parsed_ok)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=FameError.self_fame(action="raise")),
        ),
    ):
        fame_err_res = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args=f"<@{TARGET_1_ID}>",
            spec=MENTION_RAISE_FAME,
        )
    assert fame_err_res.status == "rejected"
    assert isinstance(fame_err_res.error, FameError)
    assert fame_err_res.error.code is FameErrorCode.SELF_FAME

    with (
        caplog.at_level(logging.ERROR),
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.parse_fame_mention_args", new=AsyncMock(return_value=parsed_ok)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock(side_effect=RuntimeError("unexpected"))),
    ):
        unexpected_res = await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args=f"<@{TARGET_1_ID}>",
            spec=MENTION_RAISE_FAME,
        )
    assert unexpected_res == MentionFameResult(status="error")
    assert "Failed to raise fame" in caplog.text

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(return_value=False)),
        patch("services.fame.mentions.parse_fame_mention_args", new=AsyncMock(return_value=parsed_ok)),
        patch(
            "services.fame.mentions.modify_users_fame",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await execute_mention_fame(
            db=db,
            mention_locks=locks,
            context=ctx,
            args=f"<@{TARGET_1_ID}>",
            spec=MENTION_RAISE_FAME,
        )


async def test_execute_mention_fame_success_and_lock_serialization():
    db = MagicMock()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    alice = _make_member(ACTOR_ID, display_name="Alice")
    bob = _make_member(TARGET_1_ID, display_name="Bob")
    ctx = _make_context(actor=alice, mentions=[bob])
    avatar_file = discord.File(io.BytesIO(b"png"), filename="fame_avatars.png")

    executed: set[tuple[str, str]] = set()
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_has_executed(*, db, server_id: str, message_id: str) -> bool:
        return (server_id, message_id) in executed

    async def slow_modify(*, server_id: str, source_id: str, **kwargs):
        started.set()
        await release.wait()
        executed.add((server_id, source_id))
        return {str(TARGET_1_ID): 5}

    with (
        patch("services.fame.mentions.has_mention_command_executed", new=AsyncMock(side_effect=fake_has_executed)),
        patch("services.fame.mentions.modify_users_fame", new=AsyncMock(side_effect=slow_modify)) as mock_modify,
        patch(
            "services.fame.mentions.prepare_mention_reply_assets",
            new=AsyncMock(return_value=(EmbedColor.BLURPLE.hex_value, "card_hex", avatar_file)),
        ) as mock_assets,
    ):
        t1 = asyncio.create_task(
            execute_mention_fame(
                db=db,
                mention_locks=locks,
                context=ctx,
                args=f"<@{ACTOR_ID}> <@{TARGET_1_ID}> gg",
                spec=MENTION_RAISE_FAME,
            )
        )
        await started.wait()
        t2 = asyncio.create_task(
            execute_mention_fame(
                db=db,
                mention_locks=locks,
                context=ctx,
                args=f"<@{TARGET_1_ID}> edited",
                spec=MENTION_RAISE_FAME,
            )
        )
        await asyncio.sleep(0)
        release.set()
        res1, res2 = await asyncio.gather(t1, t2)

    assert res1.status == "success"
    assert res1.parsed is not None
    assert res1.parsed.targets == (bob,)
    assert res1.parsed.all_targets == (alice, bob)
    assert res1.parsed.include_actor is True
    assert res1.parsed.message == "gg"
    assert res1.embed_color == EmbedColor.BLURPLE.hex_value
    assert res1.card_id == "card_hex"
    assert res1.avatar_file is avatar_file

    assert res2 == MentionFameResult(status="already_executed")
    mock_modify.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id=str(ACTOR_ID),
        receiver_ids=[str(TARGET_1_ID)],
        amount=1,
        source=FameSource.FAME_MENTION_COMMAND,
        source_id=str(MSG_ID),
    )
    mock_assets.assert_awaited_once_with(
        ctx=GuildContext.from_command(context=ctx, db=db),
        spec=MENTION_RAISE_FAME,
        actor_id=str(ACTOR_ID),
        all_targets=(alice, bob),
    )


async def test_execute_mention_fame_check_outcomes():
    bob = _make_member(TARGET_1_ID, display_name="Bob")
    ctx = _make_context(mentions=[bob])

    with patch(
        "services.fame.mentions.parse_fame_check_args",
        new=AsyncMock(
            return_value=FameCheckParseResult(
                error=FameError.parse(code=FameErrorCode.PARSE_MISSING_CHECK_TARGET, action="check")
            )
        ),
    ):
        rejected = await execute_mention_fame_check(db=MagicMock(), context=ctx, args=None)
    assert rejected.status == "rejected"
    assert isinstance(rejected.error, FameError)
    assert rejected.error.code is FameErrorCode.PARSE_MISSING_CHECK_TARGET

    parsed_ok = FameCheckParseResult(target=bob)
    with (
        patch("services.fame.mentions.parse_fame_check_args", new=AsyncMock(return_value=parsed_ok)),
        patch("services.fame.mentions.get_user_fame_summary", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        err_res = await execute_mention_fame_check(db=MagicMock(), context=ctx, args=f"<@{TARGET_1_ID}>")
    assert err_res == MentionFameCheckResult(status="error")

    with (
        patch("services.fame.mentions.parse_fame_check_args", new=AsyncMock(return_value=parsed_ok)),
        patch(
            "services.fame.mentions.get_user_fame_summary",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await execute_mention_fame_check(db=MagicMock(), context=ctx, args=f"<@{TARGET_1_ID}>")

    summary = FameProfileSummary(total_fame=17, embed_color=EmbedColor.BLURPLE.hex_value)
    db = MagicMock()
    with (
        patch("services.fame.mentions.parse_fame_check_args", new=AsyncMock(return_value=parsed_ok)),
        patch("services.fame.mentions.get_user_fame_summary", new=AsyncMock(return_value=summary)) as mock_summary,
    ):
        success = await execute_mention_fame_check(db=db, context=ctx, args=f"<@{TARGET_1_ID}>")
    assert success == MentionFameCheckResult(status="success", target=bob, summary=summary)
    mock_summary.assert_awaited_once_with(
        ctx=GuildContext.from_command(context=ctx, db=db),
        user=bob,
    )


async def test_execute_mention_fame_board_outcomes():
    ctx = _make_context()

    with pytest.raises(ValueError, match="page_size must be positive"):
        await execute_mention_fame_board(db=MagicMock(), context=ctx, page_size=0)

    dm_ctx = _make_context(in_dm=True)
    dm_res = await execute_mention_fame_board(db=MagicMock(), context=dm_ctx)
    assert dm_res.status == "rejected"
    assert isinstance(dm_res.error, FameError)
    assert dm_res.error.code is CommonErrorCode.GUILD_ONLY

    extra_res = await execute_mention_fame_board(db=MagicMock(), context=ctx, extra="unexpected")
    assert extra_res.status == "rejected"
    assert isinstance(extra_res.error, FameError)
    assert extra_res.error.code is FameErrorCode.PARSE_INVALID_BOARD_USAGE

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
            FameBoardEntry(user_id=str(ACTOR_ID), total_fame=20, delta_7d=5),
            FameBoardEntry(user_id=str(TARGET_1_ID), total_fame=10, delta_7d=-1),
        ),
        page=0,
        page_size=2,
        total_count=3,
        total_pages=2,
    )
    resolved_names = {str(ACTOR_ID): "Alice", str(TARGET_1_ID): "Bob"}
    db = MagicMock()
    with (
        patch("services.fame.mentions.get_server_fame_board_page", new=AsyncMock(return_value=page1)) as mock_page,
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=EmbedColor.ORANGE.hex_value)),
        patch("services.fame.mentions.resolve_display_names", new=AsyncMock(return_value=resolved_names)) as mock_names,
    ):
        success = await execute_mention_fame_board(db=db, context=ctx, extra="   ", page_size=2)

    mock_page.assert_awaited_once_with(db=db, server_id="111", page=0, page_size=2)
    mock_names.assert_awaited_once_with(
        guild=ctx.guild,
        bot=ctx.bot,
        user_ids=[str(ACTOR_ID), str(TARGET_1_ID)],
    )
    assert success == MentionFameBoardResult(
        status="success",
        page=page1,
        display_names=resolved_names,
        embed_color=EmbedColor.ORANGE.hex_value,
    )
