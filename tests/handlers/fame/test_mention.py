import io
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from db.constants import EmbedColor, FameSource
from db.fame import FameBoardEntry, FameBoardPage
from handlers.common import is_mention_command_succeeded
from handlers.fame.mention import (
    handle_mention_fame,
    handle_mention_fame_board,
    handle_mention_fame_check,
)
from services.fame.common import FameProfileSummary
from services.fame.errors import FameError, FameErrorCode
from services.fame.mentions import (
    MentionFameBoardResult,
    MentionFameCheckResult,
    MentionFameResult,
)
from services.fame.parser import FameMentionParseResult
from utils.constants import GENERIC_ERROR
from utils.lock import KeyedAsyncLock
from views.fame.board_view import FameBoardView
from views.fame.card import FameActionView, GiveFameButton
from views.fame.formatting import FAME_BOARD_PAGE_SIZE

TEST_CARD_ID = "0123456789abcdef0123456789abcdef"


def _make_member(user_id: int, *, display_name: str | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.display_name = display_name or f"User{user_id}"
    member.mention = f"<@{user_id}>"
    member.display_avatar = MagicMock()
    member.display_avatar.url = f"https://example.com/avatar_{user_id}.png"
    return member


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    return bot


def _make_context(*, reply_message: MagicMock | None = None) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = _make_member(222, display_name="Alice")
    context.guild = MagicMock(spec=discord.Guild)
    context.guild.id = 111
    context.guild.name = "Test Server"
    context.guild.icon = MagicMock(url="https://example.com/guild_111.png")
    context.reply = AsyncMock(return_value=reply_message or MagicMock(spec=discord.Message))
    return context


def _assert_non_pinging_reply(context: MagicMock) -> tuple[tuple[object, ...], dict[str, object]]:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return args, kwargs


async def test_handle_mention_fame_returns_early_outside_guild():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=False)) as mock_validate,
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock()) as mock_exec,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args="<@333>",
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_validate.assert_awaited_once_with(context=context)
    mock_exec.assert_not_awaited()
    context.reply.assert_not_awaited()


async def test_handle_mention_fame_already_executed_is_silent():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch(
            "handlers.fame.mention.execute_mention_fame",
            new=AsyncMock(return_value=MentionFameResult(status="already_executed")),
        ) as mock_exec,
        patch("handlers.fame.mention.reply_mention_usage", new=AsyncMock()) as mock_usage,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args="<@333>",
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_exec.assert_awaited_once()
    mock_usage.assert_not_awaited()
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_mention_fame_show_usage_delegates_to_reply_mention_usage():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch(
            "handlers.fame.mention.execute_mention_fame",
            new=AsyncMock(return_value=MentionFameResult(status="show_usage")),
        ),
        patch("handlers.fame.mention.reply_mention_usage", new=AsyncMock()) as mock_usage,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args=None,
            action="drop",
            action_past="dropped",
            delta=-1,
            source=FameSource.DEFAME_MENTION_COMMAND,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
        )

    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=DEFAME_COMMAND_DOCS,
        command_path="defame",
    )
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is False


@pytest.mark.parametrize(
    ("outcome", "expected_message"),
    [
        (
            MentionFameResult(
                status="rejected",
                error=FameError.parse(code=FameErrorCode.PARSE_MISSING_TARGETS, action="raise"),
            ),
            "Please mention at least one user (e.g. `@user`).",
        ),
        (
            MentionFameResult(status="rejected", error=FameError.self_fame(action="drop")),
            "You cannot drop your own fame!",
        ),
        (
            MentionFameResult(status="rejected", error=None),
            GENERIC_ERROR,
        ),
        (
            MentionFameResult(status="error"),
            GENERIC_ERROR,
        ),
        (
            MentionFameResult(status="success", parsed=None, embed_color=0x00FFFF),
            GENERIC_ERROR,
        ),
        (
            MentionFameResult(
                status="success",
                parsed=FameMentionParseResult(targets=(_make_member(333),)),
                embed_color=None,
            ),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_mention_fame_failure_outcomes(outcome: MentionFameResult, expected_message: str):
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=outcome)),
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args="bad",
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)
    assert "view" not in kwargs
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_mention_fame_success_single_target_raise():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    bob = _make_member(333, display_name="Bob")

    outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob,),
            all_targets=(bob,),
            include_actor=False,
            message="great carry!",
        ),
        embed_color=EmbedColor.BLURPLE.hex_value,
        card_id=TEST_CARD_ID,
        avatar_file=None,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=outcome)) as mock_exec,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args="<@333> great carry!",
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_exec.assert_awaited_once_with(
        db=bot.db,
        mention_locks=locks,
        context=context,
        args="<@333> great carry!",
        action="raise",
        delta=1,
        source=FameSource.FAME_MENTION_COMMAND,
    )
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "file" not in kwargs
    view = kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.message is sent_message
    assert view.db is bot.db
    assert view.actor_id == context.author.id
    assert view.target_ids == (333,)
    assert view.include_actor is False
    assert view.card_id == TEST_CARD_ID
    assert view.container.accent_colour == EmbedColor.BLURPLE.hex_value
    assert view.text_display.content == "<@222> has raised <@333>'s level of fame!"
    assert view.message_display is not None
    assert view.message_display.content == '### "great carry!"'
    assert isinstance(view.action_button, GiveFameButton)
    assert view.media_gallery is None
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_mention_fame_success_party_with_avatar_file_and_drop():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    bob = _make_member(333, display_name="Bob")
    carol = _make_member(444, display_name="Carol")

    party_sent = MagicMock(spec=discord.Message)
    party_context = _make_context(reply_message=party_sent)
    avatar_file = discord.File(io.BytesIO(b"png"), filename="fame_avatars.png")
    party_outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob,),
            all_targets=(party_context.author, bob),
            include_actor=True,
            message=None,
        ),
        embed_color=EmbedColor.GREEN.hex_value,
        card_id=TEST_CARD_ID,
        avatar_file=avatar_file,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=party_outcome)),
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=party_context,
            args="<@222> <@333>",
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    _args, party_kwargs = _assert_non_pinging_reply(party_context)
    assert party_kwargs["file"] is avatar_file
    party_view = party_kwargs["view"]
    assert isinstance(party_view, FameActionView)
    assert party_view.message is party_sent
    assert party_view.include_actor is True
    assert isinstance(party_view.media_gallery, discord.ui.MediaGallery)
    assert party_view.media_gallery.items[0].media.url == "attachment://fame_avatars.png"
    assert party_view.action_button is not None
    assert party_view.action_button.target_ids == (222, 333)

    drop_sent = MagicMock(spec=discord.Message)
    drop_context = _make_context(reply_message=drop_sent)
    drop_outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob, carol),
            all_targets=(bob, carol),
            include_actor=False,
            message="ninja",
        ),
        embed_color=EmbedColor.RED.hex_value,
        card_id=None,
        avatar_file=None,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=drop_outcome)),
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=drop_context,
            args="<@333> <@444> ninja",
            action="drop",
            action_past="dropped",
            delta=-1,
            source=FameSource.DEFAME_MENTION_COMMAND,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
        )

    _drop_args, drop_kwargs = _assert_non_pinging_reply(drop_context)
    assert "file" not in drop_kwargs
    drop_view = drop_kwargs["view"]
    assert isinstance(drop_view, FameActionView)
    assert drop_view.message is drop_sent
    assert drop_view.action_button is None
    assert drop_view.prompt_display is None
    assert drop_view.text_display.content == "<@222> has dropped <@333> and <@444>'s level of fame!"


async def test_handle_mention_fame_check_returns_early_outside_guild():
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=False)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock()) as mock_exec,
    ):
        await handle_mention_fame_check(db=db, context=context, args="<@333>")

    mock_exec.assert_not_awaited()
    context.reply.assert_not_awaited()


@pytest.mark.parametrize(
    ("outcome", "expected_message"),
    [
        (
            MentionFameCheckResult(
                status="rejected",
                error=FameError.parse(code=FameErrorCode.PARSE_MISSING_CHECK_TARGET, action="check"),
            ),
            "Please mention a user to check (Usage: `fame check @user`).",
        ),
        (MentionFameCheckResult(status="rejected", error=None), GENERIC_ERROR),
        (MentionFameCheckResult(status="error"), GENERIC_ERROR),
        (
            MentionFameCheckResult(
                status="success",
                target=None,
                summary=FameProfileSummary(total_fame=10, embed_color=0x00FFFF),
            ),
            GENERIC_ERROR,
        ),
        (
            MentionFameCheckResult(status="success", target=_make_member(333), summary=None),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_mention_fame_check_failure_and_incomplete_success(
    outcome: MentionFameCheckResult,
    expected_message: str,
):
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock(return_value=outcome)),
    ):
        await handle_mention_fame_check(db=db, context=context, args=None)

    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)


async def test_handle_mention_fame_check_success_replies_with_embed():
    db = MagicMock()
    context = _make_context()
    bob = _make_member(333, display_name="Bob")
    outcome = MentionFameCheckResult(
        status="success",
        target=bob,
        summary=FameProfileSummary(total_fame=42, embed_color=EmbedColor.PURPLE.hex_value),
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock(return_value=outcome)) as mock_exec,
    ):
        await handle_mention_fame_check(db=db, context=context, args="<@333>")

    mock_exec.assert_awaited_once_with(db=db, context=context, args="<@333>")
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Bob"
    assert embed.url == "https://discord.com/users/333"
    assert embed.color is not None and embed.color.value == EmbedColor.PURPLE.hex_value
    assert embed.fields[0].name == "Fame"
    assert embed.fields[0].value == "`42`"
    assert embed.thumbnail.url == bob.display_avatar.url
    assert is_mention_command_succeeded(context=context) is True

    failed_ctx = _make_context()
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock(return_value=outcome)),
        patch("handlers.fame.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_fame_check(db=db, context=failed_ctx, args="<@333>")
    assert is_mention_command_succeeded(context=failed_ctx) is False


async def test_handle_mention_fame_board_returns_early_outside_guild():
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=False)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock()) as mock_exec,
    ):
        await handle_mention_fame_board(bot=bot, context=context)

    mock_exec.assert_not_awaited()
    context.reply.assert_not_awaited()


@pytest.mark.parametrize(
    ("outcome", "expected_message"),
    [
        (
            MentionFameBoardResult(
                status="rejected",
                error=FameError.parse(code=FameErrorCode.PARSE_INVALID_BOARD_USAGE, action="board"),
            ),
            "Usage: `fame board`",
        ),
        (MentionFameBoardResult(status="rejected", error=None), GENERIC_ERROR),
        (MentionFameBoardResult(status="error"), GENERIC_ERROR),
        (MentionFameBoardResult(status="success", page=None, embed_color=0x00FFFF), GENERIC_ERROR),
        (
            MentionFameBoardResult(
                status="success",
                page=FameBoardPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1),
                embed_color=None,
            ),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_mention_fame_board_failure_outcomes(
    outcome: MentionFameBoardResult,
    expected_message: str,
):
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)),
    ):
        await handle_mention_fame_board(bot=bot, context=context, extra="page 2")

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)
    assert "view" not in kwargs
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_mention_fame_board_single_page_replies_with_embed_only():
    bot = _make_bot()
    context = _make_context()
    page = FameBoardPage(
        entries=(FameBoardEntry(user_id="333", total_fame=15, delta_7d=3),),
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
        total_count=1,
        total_pages=1,
    )
    outcome = MentionFameBoardResult(
        status="success",
        page=page,
        display_names={"333": "Bob"},
        embed_color=EmbedColor.GOLD.hex_value,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)) as mock_exec,
    ):
        await handle_mention_fame_board(bot=bot, context=context, extra=None)

    mock_exec.assert_awaited_once_with(
        db=bot.db,
        context=context,
        extra=None,
        page_size=FAME_BOARD_PAGE_SIZE,
    )
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "view" not in kwargs
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert embed.author.name == "Fame Board for Test Server"
    assert embed.footer.text == "1 user"
    assert "[Bob](https://discord.com/users/333)" in embed.fields[0].value


async def test_handle_mention_fame_board_multipage_replies_with_board_view_and_binds_message():
    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    entries = tuple(
        FameBoardEntry(user_id=str(1000 + idx), total_fame=50 - idx, delta_7d=idx)
        for idx in range(FAME_BOARD_PAGE_SIZE)
    )
    page = FameBoardPage(
        entries=entries,
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
        total_count=FAME_BOARD_PAGE_SIZE + 5,
        total_pages=2,
    )
    display_names = {entry.user_id: f"Member{entry.user_id}" for entry in entries}
    outcome = MentionFameBoardResult(
        status="success",
        page=page,
        display_names=display_names,
        embed_color=EmbedColor.GREEN.hex_value,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)),
    ):
        await handle_mention_fame_board(bot=bot, context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.GREEN.hex_value
    assert embed.footer.text == f"Page 1 of 2 • {FAME_BOARD_PAGE_SIZE + 5} users"

    view = kwargs["view"]
    assert isinstance(view, FameBoardView)
    assert view.db is bot.db
    assert view.author_id == context.author.id
    assert view.board_page == page
    assert view.display_names == display_names
    assert view.embed_color == EmbedColor.GREEN.hex_value
    assert view.guild is context.guild
    assert view.bot is bot
    assert view.message is sent_message
    assert is_mention_command_succeeded(context=context) is True
