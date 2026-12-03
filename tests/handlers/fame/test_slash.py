from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import EmbedColor, FameSource
from handlers.fame.slash import (
    handle_slash_adjust_fame,
    handle_slash_check_fame,
    handle_slash_fame_board,
    handle_slash_set_fame,
)
from services.errors import AdminPermissionError
from services.fame.actions import AdminSetFameResult, FameActionResult
from services.fame.common import FameProfileSummary
from services.fame.errors import DuplicateFameActionError, SelfFameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from views.fame.card import FameActionView, GiveFameButton

TEST_CARD_ID = "0123456789abcdef0123456789abcdef"


def _make_member(user_id: int, *, display_name: str = "Member", bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.display_name = display_name
    member.mention = f"<@{user_id}>"
    member.display_avatar = MagicMock()
    member.display_avatar.url = f"https://example.com/avatar_{user_id}.png"
    return member


def _make_interaction(
    *,
    guild_id: int | None = 111,
    actor_id: int = 222,
    followup_message: MagicMock | None = None,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
    else:
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.id = guild_id
    interaction.user = _make_member(actor_id, display_name="Alice")
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=followup_message or MagicMock(spec=discord.Message))
    return interaction


async def test_handle_slash_adjust_fame_rejects_outside_guild_and_invalid_inputs_before_defer():
    db = MagicMock()

    dm_interaction = _make_interaction(guild_id=None)
    bob = _make_member(333, display_name="Bob")
    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
        await handle_slash_adjust_fame(
            db=db,
            interaction=dm_interaction,
            user=bob,
            delta=1,
            action="raise",
            action_past="raised",
            source=FameSource.FAME_RAISE_COMMAND,
        )
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_interaction.response.defer.assert_not_awaited()
    mock_adjust.assert_not_awaited()

    self_interaction = _make_interaction(actor_id=222)
    self_target = _make_member(222, display_name="Alice")
    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
        await handle_slash_adjust_fame(
            db=db,
            interaction=self_interaction,
            user=self_target,
            delta=1,
            action="raise",
            action_past="raised",
            source=FameSource.FAME_RAISE_COMMAND,
        )
    self_interaction.response.send_message.assert_awaited_once_with("You cannot raise your own fame!", ephemeral=True)
    self_interaction.response.defer.assert_not_awaited()
    mock_adjust.assert_not_awaited()

    bot_interaction = _make_interaction()
    bot_target = _make_member(444, display_name="HelperBot", bot=True)
    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
        await handle_slash_adjust_fame(
            db=db,
            interaction=bot_interaction,
            user=bot_target,
            delta=-1,
            action="drop",
            action_past="dropped",
            source=FameSource.FAME_DROP_COMMAND,
        )
    bot_interaction.response.send_message.assert_awaited_once_with("You cannot drop fame for a bot!", ephemeral=True)
    bot_interaction.response.defer.assert_not_awaited()
    mock_adjust.assert_not_awaited()

    for bad_message, expected_msg in (
        ("a" * (MAX_FAME_MESSAGE_LENGTH + 1), f"Message must be {MAX_FAME_MESSAGE_LENGTH} characters or fewer."),
        ("join https://example.com", "Message cannot contain links or server invites."),
    ):
        msg_interaction = _make_interaction()
        with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
            await handle_slash_adjust_fame(
                db=db,
                interaction=msg_interaction,
                user=bob,
                delta=1,
                action="raise",
                action_past="raised",
                source=FameSource.FAME_RAISE_COMMAND,
                message=bad_message,
            )
        msg_interaction.response.send_message.assert_awaited_once_with(expected_msg, ephemeral=True)
        msg_interaction.response.defer.assert_not_awaited()
        mock_adjust.assert_not_awaited()


@pytest.mark.parametrize(
    ("delta", "action", "action_past", "source", "raw_message", "expected_message", "card_id"),
    [
        (1, "raise", "raised", FameSource.FAME_RAISE_COMMAND, "  Great carry!  ", '### "Great carry!"', TEST_CARD_ID),
        (-1, "drop", "dropped", FameSource.FAME_DROP_COMMAND, "   \t ", None, None),
    ],
)
async def test_handle_slash_adjust_fame_success_defers_and_sends_action_view(
    delta: int,
    action: str,
    action_past: str,
    source: FameSource,
    raw_message: str,
    expected_message: str | None,
    card_id: str | None,
):
    db = MagicMock()
    sent_message = MagicMock(spec=discord.Message)
    interaction = _make_interaction(followup_message=sent_message)
    bob = _make_member(333, display_name="Bob")

    events: list[str] = []
    interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    result = FameActionResult(
        new_totals={"333": 10},
        embed_color=EmbedColor.BLURPLE.hex_value,
        card_id=card_id,
    )

    async def fake_adjust(**kwargs):
        events.append("service")
        return result

    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock(side_effect=fake_adjust)) as mock_adjust:
        await handle_slash_adjust_fame(
            db=db,
            interaction=interaction,
            user=bob,
            delta=delta,
            action=action,
            action_past=action_past,
            source=source,
            message=raw_message,
        )

    assert events == ["defer", "service"]
    interaction.response.defer.assert_awaited_once_with()
    mock_adjust.assert_awaited_once_with(
        db=db,
        guild_id=111,
        actor_id=222,
        target_id=333,
        delta=delta,
        action=action,
        source=source,
    )

    interaction.followup.send.assert_awaited_once()
    send_kwargs = interaction.followup.send.await_args.kwargs
    view = send_kwargs["view"]
    assert isinstance(view, FameActionView)
    assert view.message is sent_message
    assert view.db is db
    assert view.actor_id == 222
    assert view.target_ids == (333,)
    assert view.container.accent_colour == EmbedColor.BLURPLE.hex_value
    assert action_past in view.text_display.content
    if expected_message is None:
        assert view.message_display is None
    else:
        assert view.message_display is not None
        assert view.message_display.content == expected_message
    if card_id is not None:
        assert isinstance(view.action_button, GiveFameButton)
    else:
        assert view.action_button is None

    allowed_mentions = send_kwargs["allowed_mentions"]
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users == [interaction.user, bob]


@pytest.mark.parametrize(
    ("raised_error", "expected_message"),
    [
        (
            DuplicateFameActionError(source=FameSource.FAME_RAISE_COMMAND, target_ids=["333"]),
            "You have already performed this fame action for <@333>!",
        ),
        (
            RuntimeError("Mongo timeout"),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_slash_adjust_fame_handles_errors_after_defer(
    raised_error: Exception,
    expected_message: str,
):
    db = MagicMock()
    interaction = _make_interaction()
    bob = _make_member(333, display_name="Bob")

    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock(side_effect=raised_error)):
        await handle_slash_adjust_fame(
            db=db,
            interaction=interaction,
            user=bob,
            delta=1,
            action="raise",
            action_past="raised",
            source=FameSource.FAME_RAISE_COMMAND,
        )

    interaction.response.defer.assert_awaited_once_with()
    interaction.delete_original_response.assert_awaited_once_with()
    interaction.followup.send.assert_awaited_once_with(expected_message, ephemeral=True)


async def test_handle_slash_set_fame_rejects_outside_guild_and_bot_target_before_defer():
    db = MagicMock()

    dm_interaction = _make_interaction(guild_id=None)
    bob = _make_member(333, display_name="Bob")
    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        await handle_slash_set_fame(db=db, interaction=dm_interaction, user=bob, value=10)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_interaction.response.defer.assert_not_awaited()
    mock_set.assert_not_awaited()

    bot_interaction = _make_interaction()
    bot_target = _make_member(444, display_name="HelperBot", bot=True)
    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        await handle_slash_set_fame(db=db, interaction=bot_interaction, user=bot_target, value=10)
    bot_interaction.response.send_message.assert_awaited_once_with("You cannot set fame for a bot!", ephemeral=True)
    bot_interaction.response.defer.assert_not_awaited()
    mock_set.assert_not_awaited()


async def test_handle_slash_set_fame_success_allows_self_target_and_sends_embed():
    db = MagicMock()
    interaction = _make_interaction(actor_id=222)
    self_target = _make_member(222, display_name="Alice")

    events: list[str] = []
    interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    result = AdminSetFameResult(new_total=42, embed_color=EmbedColor.GOLD.hex_value)

    async def fake_set(**kwargs):
        events.append("service")
        return result

    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock(side_effect=fake_set)) as mock_set:
        await handle_slash_set_fame(db=db, interaction=interaction, user=self_target, value=42)

    assert events == ["defer", "service"]
    interaction.response.defer.assert_awaited_once_with()
    mock_set.assert_awaited_once_with(
        db=db,
        guild_id=111,
        actor=interaction.user,
        target_id=222,
        new_fame=42,
    )
    interaction.delete_original_response.assert_not_awaited()
    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert "set" in embed.description
    assert "`42`" in embed.description


@pytest.mark.parametrize(
    ("raised_error", "expected_message"),
    [
        (AdminPermissionError(), ADMIN_PERMISSION_ERROR),
        (SelfFameError(action="set"), "You cannot set your own fame!"),
        (RuntimeError("unexpected"), GENERIC_ERROR),
    ],
)
async def test_handle_slash_set_fame_handles_errors_after_defer(
    raised_error: Exception,
    expected_message: str,
):
    db = MagicMock()
    interaction = _make_interaction()
    bob = _make_member(333, display_name="Bob")

    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock(side_effect=raised_error)):
        await handle_slash_set_fame(db=db, interaction=interaction, user=bob, value=42)

    interaction.response.defer.assert_awaited_once_with()
    interaction.delete_original_response.assert_awaited_once_with()
    interaction.followup.send.assert_awaited_once_with(expected_message, ephemeral=True)


async def test_handle_slash_check_fame_rejects_outside_guild_and_defaults_or_uses_target():
    db = MagicMock()

    dm_interaction = _make_interaction(guild_id=None)
    with patch("handlers.fame.slash.get_user_fame_summary", new=AsyncMock()) as mock_summary:
        await handle_slash_check_fame(db=db, interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    mock_summary.assert_not_awaited()

    self_interaction = _make_interaction(actor_id=222)
    with patch(
        "handlers.fame.slash.get_user_fame_summary",
        new=AsyncMock(return_value=FameProfileSummary(total_fame=7, embed_color=EmbedColor.GREEN.hex_value)),
    ) as mock_summary:
        await handle_slash_check_fame(db=db, interaction=self_interaction, user=None)
    mock_summary.assert_awaited_once_with(db=db, guild_id=111, user_id=222)
    self_embed = self_interaction.response.send_message.await_args.kwargs["embed"]
    assert isinstance(self_embed, discord.Embed)
    assert self_embed.title == "Alice"
    assert self_embed.fields[0].value == "`7`"
    assert self_embed.color is not None and self_embed.color.value == EmbedColor.GREEN.hex_value

    target_interaction = _make_interaction(actor_id=222)
    bob = _make_member(333, display_name="Bob")
    with patch(
        "handlers.fame.slash.get_user_fame_summary",
        new=AsyncMock(return_value=FameProfileSummary(total_fame=25, embed_color=EmbedColor.PURPLE.hex_value)),
    ) as mock_summary:
        await handle_slash_check_fame(db=db, interaction=target_interaction, user=bob)
    mock_summary.assert_awaited_once_with(db=db, guild_id=111, user_id=333)
    target_embed = target_interaction.response.send_message.await_args.kwargs["embed"]
    assert target_embed.title == "Bob"
    assert target_embed.fields[0].value == "`25`"
    assert target_embed.color is not None and target_embed.color.value == EmbedColor.PURPLE.hex_value


@pytest.mark.parametrize(("guild_id", "expected_color"), [(111, EmbedColor.RED.hex_value), (None, 0x00FFFF)])
async def test_handle_slash_fame_board_with_and_without_guild(guild_id: int | None, expected_color: int):
    db = MagicMock()
    interaction = _make_interaction(guild_id=guild_id)

    with patch("handlers.fame.slash.get_embed_color", new=AsyncMock(return_value=expected_color)) as mock_color:
        await handle_slash_fame_board(db=db, interaction=interaction)

    mock_color.assert_awaited_once_with(db=db, guild_id=guild_id)
    interaction.response.send_message.assert_awaited_once()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert "Aqua Fame Report" in embed.title
    assert embed.color is not None and embed.color.value == expected_color
