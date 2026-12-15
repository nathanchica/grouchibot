import io
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from command_docs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from data.server_config.constants import EmbedColor
from handlers.common import is_mention_command_succeeded
from handlers.fame.mention import (
    handle_mention_fame,
    handle_mention_fame_board,
    handle_mention_fame_check,
)
from services.fame.common import (
    MENTION_DROP_FAME,
    MENTION_RAISE_FAME,
    FameProfileSummary,
    ResolvedFameReactionEmoji,
)
from services.fame.errors import FameError, FameErrorCode
from services.fame.mentions import (
    MentionFameBoardResult,
    MentionFameCheckResult,
    MentionFameResult,
)
from services.fame.parser import FameMentionParseResult
from utils.constants import GENERIC_ERROR
from utils.lock import KeyedAsyncLock
from utils.user import ResolvedUserProfile
from views.fame.board_image import FameBoardPayload
from views.fame.board_view import FameBoardView
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_board_table_embed,
)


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
    return MagicMock(spec=commands.Bot)


def _make_context(
    *,
    reply_message: MagicMock | None = None,
    author_message: MagicMock | None = None,
) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = _make_member(222, display_name="Alice")
    context.guild = MagicMock(spec=discord.Guild)
    context.guild.id = 111
    context.guild.name = "Test Server"
    context.guild.icon = MagicMock(url="https://example.com/guild_111.png")
    context.channel = MagicMock(id=555)
    author_msg = author_message or MagicMock(spec=discord.Message, id=888, channel=context.channel)
    if not isinstance(getattr(author_msg, "add_reaction", None), AsyncMock):
        author_msg.add_reaction = AsyncMock()
    context.message = author_msg
    msg = reply_message or MagicMock(spec=discord.Message, id=999, channel=context.channel)
    if not isinstance(getattr(msg, "add_reaction", None), AsyncMock):
        msg.add_reaction = AsyncMock()
    if not isinstance(getattr(msg, "edit", None), AsyncMock):
        msg.edit = AsyncMock()
    context.reply = AsyncMock(return_value=msg)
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
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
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
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_validate.assert_awaited_once_with(context=context)
    mock_exec.assert_not_awaited()
    context.reply.assert_not_awaited()


async def test_handle_mention_fame_already_executed_is_silent():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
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
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_exec.assert_awaited_once()
    mock_usage.assert_not_awaited()
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_mention_fame_show_usage_delegates_to_reply_mention_usage():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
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
            spec=MENTION_DROP_FAME,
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
            MentionFameResult(status="success", parsed=None),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_mention_fame_failure_outcomes(outcome: MentionFameResult, expected_message: str):
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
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
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)
    assert "view" not in kwargs
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_mention_fame_success_single_target_raise_and_finalize_order():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
    events: list[str] = []
    author_message = MagicMock(spec=discord.Message, id=888, channel=MagicMock(id=555))
    sent_message = MagicMock(spec=discord.Message, id=999, channel=MagicMock(id=555))
    sent_message.add_reaction = AsyncMock()

    async def _fake_react(emoji: object) -> None:
        del emoji
        events.append("react")

    author_message.add_reaction = AsyncMock(side_effect=_fake_react)
    context = _make_context(reply_message=sent_message, author_message=author_message)
    bob = _make_member(333, display_name="Bob")
    join_emoji = ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍")

    outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob,),
            all_targets=(bob,),
            include_actor=False,
        ),
        join_emoji=join_emoji,
    )

    async def _fake_persist(**kwargs):
        del kwargs
        events.append("persist")
        return True

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=outcome)) as mock_exec,
        patch(
            "handlers.fame.mention.persist_fame_message_safely", new=AsyncMock(side_effect=_fake_persist)
        ) as mock_save,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=context,
            args="<@333> great carry!",
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    mock_exec.assert_awaited_once_with(
        mention_locks=locks,
        context=context,
        args="<@333> great carry!",
        spec=MENTION_RAISE_FAME,
    )
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == (
        "<@222> has raised <@333>'s level of fame. "
        "React to <@222>'s message with 👍 to also raise their level of fame.",
    )
    assert "view" not in kwargs
    assert "embed" not in kwargs
    assert events == ["persist", "react"]
    mock_save.assert_awaited_once()
    assert mock_save.await_args.kwargs["message_id"] == 888
    assert mock_save.await_args.kwargs["reply_message_id"] == 999
    assert mock_save.await_args.kwargs["channel_id"] == 555
    assert mock_save.await_args.kwargs["actor_id"] == 222
    assert mock_save.await_args.kwargs["target_ids"] == [333]
    author_message.add_reaction.assert_awaited_once_with("👍")
    sent_message.add_reaction.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_mention_fame_success_party_drop_and_failure_fallbacks():
    bot = _make_bot()
    locks: KeyedAsyncLock[tuple[int, int]] = KeyedAsyncLock()
    bob = _make_member(333, display_name="Bob")
    carol = _make_member(444, display_name="Carol")

    party_author_msg = MagicMock(spec=discord.Message, id=889, channel=MagicMock(id=555))
    party_author_msg.add_reaction = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
    )
    party_sent = MagicMock(spec=discord.Message, id=1001, channel=MagicMock(id=555))
    party_sent.add_reaction = AsyncMock()
    party_context = _make_context(reply_message=party_sent, author_message=party_author_msg)
    custom_emoji = MagicMock(spec=discord.Emoji)
    custom_emoji.id = 777
    join_emoji = ResolvedFameReactionEmoji(
        reaction_emoji="777",
        emoji_display="<:fame:777>",
        react_arg=custom_emoji,
    )
    party_outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob,),
            all_targets=(party_context.author, bob),
            include_actor=True,
        ),
        join_emoji=join_emoji,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=party_outcome)),
        patch("handlers.fame.mention.persist_fame_message_safely", new=AsyncMock(return_value=True)) as mock_save,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=party_context,
            args="<@222> <@333>",
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    party_args, _party_kwargs = _assert_non_pinging_reply(party_context)
    assert party_args == (
        "<@222> has raised <@333>'s level of fame. "
        "React to <@222>'s message with <:fame:777> to also raise their level of fame.",
    )
    assert mock_save.await_args.kwargs["message_id"] == 889
    assert mock_save.await_args.kwargs["reply_message_id"] == 1001
    assert mock_save.await_args.kwargs["target_ids"] == [222, 333]
    party_author_msg.add_reaction.assert_awaited_once_with(custom_emoji)
    party_sent.add_reaction.assert_not_awaited()

    # Drop command sends plain reply without reaction prompt, persistence, or reactions
    drop_author_msg = MagicMock(spec=discord.Message, id=890, channel=MagicMock(id=555))
    drop_author_msg.add_reaction = AsyncMock()
    drop_sent = MagicMock(spec=discord.Message, id=1002, channel=MagicMock(id=555))
    drop_sent.add_reaction = AsyncMock()
    drop_context = _make_context(reply_message=drop_sent, author_message=drop_author_msg)
    drop_outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob, carol),
            all_targets=(bob, carol),
            include_actor=False,
        ),
        join_emoji=None,
    )

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=drop_outcome)),
        patch("handlers.fame.mention.persist_fame_message_safely", new=AsyncMock()) as mock_drop_save,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=drop_context,
            args="<@333> <@444> ninja",
            spec=MENTION_DROP_FAME,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
        )

    drop_args, drop_kwargs = _assert_non_pinging_reply(drop_context)
    assert drop_args == ("<@222> has dropped <@333> and <@444>'s level of fame.",)
    assert "view" not in drop_kwargs
    mock_drop_save.assert_not_awaited()
    drop_author_msg.add_reaction.assert_not_awaited()
    drop_sent.add_reaction.assert_not_awaited()

    # When send_non_pinging_reply returns None, still persists with reply_message_id=None and seeds reaction
    no_reply_author = MagicMock(spec=discord.Message, id=891, channel=MagicMock(id=555))
    no_reply_author.add_reaction = AsyncMock()
    no_reply_ctx = _make_context(author_message=no_reply_author)
    single_outcome = MentionFameResult(
        status="success",
        parsed=FameMentionParseResult(
            targets=(bob,),
            all_targets=(no_reply_ctx.author, bob),
            include_actor=True,
        ),
        join_emoji=join_emoji,
    )
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=single_outcome)),
        patch("handlers.fame.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
        patch(
            "handlers.fame.mention.persist_fame_message_safely", new=AsyncMock(return_value=True)
        ) as mock_no_reply_save,
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=no_reply_ctx,
            args="<@222> <@333>",
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )
    assert mock_no_reply_save.await_args.kwargs["message_id"] == 891
    assert mock_no_reply_save.await_args.kwargs["reply_message_id"] is None
    no_reply_author.add_reaction.assert_awaited_once_with(custom_emoji)

    # When persistence fails, skip add_reaction and best-effort edit away the reaction prompt
    unpersisted_author = MagicMock(spec=discord.Message, id=892, channel=MagicMock(id=555))
    unpersisted_author.add_reaction = AsyncMock()
    unpersisted_reply = MagicMock(spec=discord.Message, id=1004, channel=MagicMock(id=555))
    unpersisted_reply.edit = AsyncMock()
    unpersisted_ctx = _make_context(reply_message=unpersisted_reply, author_message=unpersisted_author)
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=single_outcome)),
        patch("handlers.fame.mention.persist_fame_message_safely", new=AsyncMock(return_value=False)),
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=unpersisted_ctx,
            args="<@222> <@333>",
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )
    unpersisted_author.add_reaction.assert_not_awaited()
    unpersisted_reply.edit.assert_awaited_once()
    assert unpersisted_reply.edit.await_args.kwargs["content"] == "<@222> has raised <@333>'s level of fame."
    allowed = unpersisted_reply.edit.await_args.kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert allowed.users is False

    # HTTPException during fallback edit is logged and swallowed cleanly
    failing_author = MagicMock(spec=discord.Message, id=893, channel=MagicMock(id=555))
    failing_author.add_reaction = AsyncMock()
    failing_reply = MagicMock(spec=discord.Message, id=1005, channel=MagicMock(id=555))
    failing_reply.edit = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), "Server error")
    )
    failing_ctx = _make_context(reply_message=failing_reply, author_message=failing_author)
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame", new=AsyncMock(return_value=single_outcome)),
        patch("handlers.fame.mention.persist_fame_message_safely", new=AsyncMock(return_value=False)),
    ):
        await handle_mention_fame(
            bot=bot,
            mention_locks=locks,
            context=failing_ctx,
            args="<@333>",
            spec=MENTION_RAISE_FAME,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )
    failing_author.add_reaction.assert_not_awaited()
    failing_reply.edit.assert_awaited_once()


async def test_handle_mention_fame_check_returns_early_outside_guild():
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=False)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock()) as mock_exec,
    ):
        await handle_mention_fame_check(context=context, args="<@333>")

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
    context = _make_context()

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_check", new=AsyncMock(return_value=outcome)),
    ):
        await handle_mention_fame_check(context=context, args=None)

    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)


async def test_handle_mention_fame_check_success_replies_with_embed():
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
        await handle_mention_fame_check(context=context, args="<@333>")

    mock_exec.assert_awaited_once_with(context=context, args="<@333>")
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
        await handle_mention_fame_check(context=failed_ctx, args="<@333>")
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
                page=UserFameTotalsPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1),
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


async def test_handle_mention_fame_board_single_page_empty_and_graphic_reply():
    bot = _make_bot()
    context = _make_context()
    page = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=15, delta=3),),
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
        total_count=1,
        total_pages=1,
    )
    profiles = {"333": ResolvedUserProfile(display_name="Bob")}
    outcome = MentionFameBoardResult(
        status="success",
        page=page,
        profiles=profiles,
        embed_color=EmbedColor.GOLD.hex_value,
    )
    board_file = discord.File(io.BytesIO(b"png"), filename="fame_board_p1.png")
    payload = FameBoardPayload(embed=None, file=board_file)

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)) as mock_exec,
        patch("handlers.fame.mention.build_fame_board_payload", new=AsyncMock(return_value=payload)) as mock_payload,
    ):
        await handle_mention_fame_board(bot=bot, context=context, extra=None)

    mock_exec.assert_awaited_once_with(
        context=context,
        extra=None,
        page_size=FAME_BOARD_PAGE_SIZE,
    )
    mock_payload.assert_awaited_once_with(
        board_page=page,
        profiles=profiles,
        embed_color=EmbedColor.GOLD.hex_value,
        guild=context.guild,
    )
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "view" not in kwargs
    assert "embed" not in kwargs
    assert kwargs["file"] is board_file
    assert is_mention_command_succeeded(context=context) is True

    # Empty board / table fallback sends embed with file=None
    empty_ctx = _make_context()
    empty_page = UserFameTotalsPage(entries=(), page=0, page_size=FAME_BOARD_PAGE_SIZE, total_count=0, total_pages=1)
    empty_outcome = MentionFameBoardResult(
        status="success",
        page=empty_page,
        profiles={},
        embed_color=EmbedColor.GOLD.hex_value,
    )
    empty_embed = build_fame_board_table_embed(
        entries=(),
        embed_color=EmbedColor.GOLD.hex_value,
        guild=empty_ctx.guild,
    )
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=empty_outcome)),
        patch(
            "handlers.fame.mention.build_fame_board_payload",
            new=AsyncMock(return_value=FameBoardPayload(embed=empty_embed, file=None)),
        ),
    ):
        await handle_mention_fame_board(bot=bot, context=empty_ctx, extra=None)
    _, empty_kwargs = _assert_non_pinging_reply(empty_ctx)
    assert empty_kwargs["embed"] is empty_embed
    assert "file" not in empty_kwargs


async def test_handle_mention_fame_board_multipage_replies_with_board_view_and_stops_on_send_failure():
    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    entries = tuple(
        UserFameTotalEntry(user_id=1000 + idx, total_fame=50 - idx, delta=idx) for idx in range(FAME_BOARD_PAGE_SIZE)
    )
    page = UserFameTotalsPage(
        entries=entries,
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
        total_count=FAME_BOARD_PAGE_SIZE + 5,
        total_pages=2,
    )
    profiles = {str(entry.user_id): ResolvedUserProfile(display_name=f"Member{entry.user_id}") for entry in entries}
    outcome = MentionFameBoardResult(
        status="success",
        page=page,
        profiles=profiles,
        embed_color=EmbedColor.GREEN.hex_value,
    )
    board_file = discord.File(io.BytesIO(b"png"), filename="fame_board_p1.png")
    payload = FameBoardPayload(embed=None, file=board_file)

    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)),
        patch("handlers.fame.mention.build_fame_board_payload", new=AsyncMock(return_value=payload)),
    ):
        await handle_mention_fame_board(bot=bot, context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "embed" not in kwargs
    assert kwargs["file"] is board_file

    view = kwargs["view"]
    assert isinstance(view, FameBoardView)
    assert view.author_id == context.author.id
    assert view.board_page == page
    assert view.profiles == profiles
    assert view.embed_color == EmbedColor.GREEN.hex_value
    assert view.guild is context.guild
    assert view.bot is bot
    assert view.message is sent_message
    assert is_mention_command_succeeded(context=context) is True

    failed_ctx = _make_context()
    with (
        patch("handlers.fame.mention.validate_mention_guild", new=AsyncMock(return_value=True)),
        patch("handlers.fame.mention.execute_mention_fame_board", new=AsyncMock(return_value=outcome)),
        patch("handlers.fame.mention.build_fame_board_payload", new=AsyncMock(return_value=payload)),
        patch("handlers.fame.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
        patch.object(FameBoardView, "stop", autospec=True) as mock_stop,
    ):
        await handle_mention_fame_board(bot=bot, context=failed_ctx)
    mock_stop.assert_called_once()
    assert is_mention_command_succeeded(context=failed_ctx) is False
