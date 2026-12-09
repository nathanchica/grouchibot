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
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.fame.actions import AdminSetFameResult, FameActionResult
from services.fame.common import (
    SLASH_DROP_FAME,
    SLASH_RAISE_FAME,
    FameActionSpec,
    FameProfileSummary,
    ResolvedFameReactionEmoji,
)
from services.fame.errors import FameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR


def _make_member(
    user_id: int,
    *,
    display_name: str = "Member",
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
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
    interaction.channel_id = 555
    interaction.user = _make_member(actor_id, display_name="Alice")
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    msg = followup_message or MagicMock(spec=discord.Message, id=999, channel=MagicMock(id=555))
    if not isinstance(getattr(msg, "add_reaction", None), AsyncMock):
        msg.add_reaction = AsyncMock()
    interaction.followup.send = AsyncMock(return_value=msg)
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
            spec=SLASH_RAISE_FAME,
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
            spec=SLASH_RAISE_FAME,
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
            spec=SLASH_DROP_FAME,
        )
    bot_interaction.response.send_message.assert_awaited_once_with("You cannot drop fame for a bot!", ephemeral=True)
    bot_interaction.response.defer.assert_not_awaited()
    mock_adjust.assert_not_awaited()

    system_interaction = _make_interaction()
    system_target = _make_member(555, display_name="Discord", system=True)
    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
        await handle_slash_adjust_fame(
            db=db,
            interaction=system_interaction,
            user=system_target,
            spec=SLASH_RAISE_FAME,
        )
    system_interaction.response.send_message.assert_awaited_once_with(
        "You cannot raise fame for a system account!",
        ephemeral=True,
    )
    system_interaction.response.defer.assert_not_awaited()
    mock_adjust.assert_not_awaited()


@pytest.mark.parametrize(
    ("spec", "join_emoji", "expected_text"),
    [
        (
            SLASH_RAISE_FAME,
            ResolvedFameReactionEmoji(reaction_emoji="👍", emoji_display="👍", react_arg="👍"),
            (
                "<@222> has raised <@333>'s level of fame. "
                "React to this message with 👍 to also raise their level of fame."
            ),
        ),
        (
            SLASH_DROP_FAME,
            None,
            "<@222> has dropped <@333>'s level of fame.",
        ),
    ],
)
async def test_handle_slash_adjust_fame_success_defers_and_sends_plain_reply(
    spec: FameActionSpec,
    join_emoji: ResolvedFameReactionEmoji | None,
    expected_text: str,
):
    sent_message = MagicMock(spec=discord.Message, id=999, channel=MagicMock(id=555))
    sent_message.add_reaction = AsyncMock()
    interaction = _make_interaction(followup_message=sent_message)
    bob = _make_member(333, display_name="Bob")

    events: list[str] = []
    interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    result = FameActionResult(
        new_totals={"333": 10},
        join_emoji=join_emoji,
    )

    async def fake_adjust(**kwargs):
        events.append("service")
        return result

    with (
        patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock(side_effect=fake_adjust)) as mock_adjust,
        patch("handlers.fame.common.persist_fame_message_safely", new=AsyncMock(return_value=True)) as mock_save,
    ):
        await handle_slash_adjust_fame(
            db=None,
            interaction=interaction,
            user=bob,
            spec=spec,
        )

    assert events == ["defer", "service"]
    interaction.response.defer.assert_awaited_once_with()
    mock_adjust.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(db=None, interaction=interaction),
        actor=interaction.user,
        target=bob,
        spec=spec,
    )

    interaction.followup.send.assert_awaited_once()
    send_args = interaction.followup.send.await_args.args
    send_kwargs = interaction.followup.send.await_args.kwargs
    assert send_args == (expected_text,)
    assert send_kwargs["wait"] is True
    assert "view" not in send_kwargs
    allowed_mentions = send_kwargs["allowed_mentions"]
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users is False

    if join_emoji is not None:
        mock_save.assert_awaited_once()
        assert mock_save.await_args.kwargs["message_id"] == 999
        assert mock_save.await_args.kwargs["channel_id"] == 555
        assert mock_save.await_args.kwargs["actor_id"] == 222
        assert mock_save.await_args.kwargs["target_ids"] == [333]
        assert mock_save.await_args.kwargs["reaction_emoji"] == join_emoji.reaction_emoji
        assert mock_save.await_args.kwargs["emoji_display"] == join_emoji.emoji_display
        sent_message.add_reaction.assert_awaited_once_with(join_emoji.react_arg)
    else:
        mock_save.assert_not_awaited()
        sent_message.add_reaction.assert_not_awaited()


@pytest.mark.parametrize(
    ("raised_error", "expected_message"),
    [
        (
            FameError.duplicate_action(source=FameSource.FAME_RAISE_COMMAND, target_ids=["333"]),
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
            spec=SLASH_RAISE_FAME,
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
        ctx=GuildContext.from_interaction(db=db, interaction=interaction),
        actor=interaction.user,
        target=self_target,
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
        (FameError.self_fame(action="set"), "You cannot set your own fame!"),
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
    mock_summary.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(db=db, interaction=self_interaction),
        user=self_interaction.user,
    )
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
    mock_summary.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(db=db, interaction=target_interaction),
        user=bob,
    )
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

    mock_color.assert_awaited_once_with(db=db, guild_id=guild_id, use_postgres=True)
    interaction.response.send_message.assert_awaited_once()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert "Aqua Fame Report" in embed.title
    assert embed.color is not None and embed.color.value == expected_color
