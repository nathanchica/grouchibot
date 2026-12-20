import io
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.fame.constants import FameSource
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from data.server_config.constants import EmbedColor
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
    FameBoardLoadResult,
    FameProfileSummary,
)
from services.fame.errors import FameError
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.user import ResolvedUserProfile
from views.fame.board_image import FameBoardPayload
from views.fame.board_view import FameBoardView
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    build_fame_board_table_embed,
)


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
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    msg = followup_message or MagicMock(spec=discord.Message, id=999, channel=MagicMock(id=555))
    if not isinstance(getattr(msg, "add_reaction", None), AsyncMock):
        msg.add_reaction = AsyncMock()
    interaction.followup.send = AsyncMock(return_value=msg)
    return interaction


async def test_handle_slash_adjust_fame_rejects_outside_guild_and_invalid_inputs_before_defer():
    dm_interaction = _make_interaction(guild_id=None)
    bob = _make_member(333, display_name="Bob")
    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock()) as mock_adjust:
        await handle_slash_adjust_fame(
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
    ("spec", "expected_text"),
    [
        (
            SLASH_RAISE_FAME,
            "<@222> has raised <@333>'s level of fame.",
        ),
        (
            SLASH_DROP_FAME,
            "<@222> has dropped <@333>'s level of fame.",
        ),
    ],
)
async def test_handle_slash_adjust_fame_success_defers_and_sends_plain_reply(
    spec: FameActionSpec,
    expected_text: str,
):
    sent_message = MagicMock(spec=discord.Message, id=999, channel=MagicMock(id=555))
    sent_message.add_reaction = AsyncMock()
    interaction = _make_interaction(followup_message=sent_message)
    bob = _make_member(333, display_name="Bob")

    events: list[str] = []
    interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    result = FameActionResult(new_totals={333: 10})

    async def fake_adjust(**kwargs):
        events.append("service")
        return result

    with (
        patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock(side_effect=fake_adjust)) as mock_adjust,
        patch("services.fame.common.create_fame_message", new=AsyncMock()) as mock_create_msg,
    ):
        await handle_slash_adjust_fame(
            interaction=interaction,
            user=bob,
            spec=spec,
        )

    assert events == ["defer", "service"]
    interaction.response.defer.assert_awaited_once_with()
    mock_adjust.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=interaction),
        actor=interaction.user,
        target=bob,
        spec=spec,
    )

    interaction.followup.send.assert_awaited_once()
    send_args = interaction.followup.send.await_args.args
    send_kwargs = interaction.followup.send.await_args.kwargs
    assert send_args == (expected_text,)
    assert "wait" not in send_kwargs
    assert "view" not in send_kwargs
    allowed_mentions = send_kwargs["allowed_mentions"]
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users is False
    mock_create_msg.assert_not_awaited()
    sent_message.add_reaction.assert_not_awaited()


@pytest.mark.parametrize(
    ("raised_error", "expected_message"),
    [
        (
            FameError.duplicate_action(source=FameSource.FAME_RAISE_COMMAND, target_ids=[333]),
            "You have already performed this fame action for <@333>!",
        ),
        (
            RuntimeError("Database timeout"),
            GENERIC_ERROR,
        ),
    ],
)
async def test_handle_slash_adjust_fame_handles_errors_after_defer(
    raised_error: Exception,
    expected_message: str,
):
    interaction = _make_interaction()
    bob = _make_member(333, display_name="Bob")

    with patch("handlers.fame.slash.adjust_user_fame", new=AsyncMock(side_effect=raised_error)):
        await handle_slash_adjust_fame(
            interaction=interaction,
            user=bob,
            spec=SLASH_RAISE_FAME,
        )

    interaction.response.defer.assert_awaited_once_with()
    interaction.delete_original_response.assert_awaited_once_with()
    interaction.followup.send.assert_awaited_once_with(expected_message, ephemeral=True)


async def test_handle_slash_set_fame_rejects_outside_guild_and_bot_target_before_defer():
    dm_interaction = _make_interaction(guild_id=None)
    bob = _make_member(333, display_name="Bob")
    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        await handle_slash_set_fame(interaction=dm_interaction, user=bob, value=10)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_interaction.response.defer.assert_not_awaited()
    mock_set.assert_not_awaited()

    bot_interaction = _make_interaction()
    bot_target = _make_member(444, display_name="HelperBot", bot=True)
    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        await handle_slash_set_fame(interaction=bot_interaction, user=bot_target, value=10)
    bot_interaction.response.send_message.assert_awaited_once_with("You cannot set fame for a bot!", ephemeral=True)
    bot_interaction.response.defer.assert_not_awaited()
    mock_set.assert_not_awaited()


async def test_handle_slash_set_fame_success_allows_self_target_and_sends_embed():
    interaction = _make_interaction(actor_id=222)
    self_target = _make_member(222, display_name="Alice")

    events: list[str] = []
    interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
    result = AdminSetFameResult(new_total=42, embed_color=EmbedColor.GOLD.hex_value)

    async def fake_set(**kwargs):
        events.append("service")
        return result

    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock(side_effect=fake_set)) as mock_set:
        await handle_slash_set_fame(interaction=interaction, user=self_target, value=42)

    assert events == ["defer", "service"]
    interaction.response.defer.assert_awaited_once_with()
    mock_set.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=interaction),
        actor=interaction.user,
        target=self_target,
        new_fame=42,
    )
    interaction.delete_original_response.assert_not_awaited()
    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert embed.description is not None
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
    interaction = _make_interaction()
    bob = _make_member(333, display_name="Bob")

    with patch("handlers.fame.slash.set_user_fame_as_admin", new=AsyncMock(side_effect=raised_error)):
        await handle_slash_set_fame(interaction=interaction, user=bob, value=42)

    interaction.response.defer.assert_awaited_once_with()
    interaction.delete_original_response.assert_awaited_once_with()
    interaction.followup.send.assert_awaited_once_with(expected_message, ephemeral=True)


async def test_handle_slash_check_fame_rejects_outside_guild_and_defaults_or_uses_target():
    dm_interaction = _make_interaction(guild_id=None)
    with patch("handlers.fame.slash.get_user_fame_summary", new=AsyncMock()) as mock_summary:
        await handle_slash_check_fame(interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_interaction.response.defer.assert_not_awaited()
    mock_summary.assert_not_awaited()

    self_interaction = _make_interaction(actor_id=222)
    with patch(
        "handlers.fame.slash.get_user_fame_summary",
        new=AsyncMock(return_value=FameProfileSummary(total_fame=7, embed_color=EmbedColor.GREEN.hex_value)),
    ) as mock_summary:
        await handle_slash_check_fame(interaction=self_interaction, user=None)
    self_interaction.response.defer.assert_awaited_once_with()
    mock_summary.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=self_interaction),
        user=self_interaction.user,
    )
    self_embed = self_interaction.followup.send.await_args.kwargs["embed"]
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
        await handle_slash_check_fame(interaction=target_interaction, user=bob)
    target_interaction.response.defer.assert_awaited_once_with()
    mock_summary.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=target_interaction),
        user=bob,
    )
    target_embed = target_interaction.followup.send.await_args.kwargs["embed"]
    assert target_embed.title == "Bob"
    assert target_embed.fields[0].value == "`25`"
    assert target_embed.color is not None and target_embed.color.value == EmbedColor.PURPLE.hex_value

    err_interaction = _make_interaction(actor_id=222)
    with patch("handlers.fame.slash.get_user_fame_summary", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_check_fame(interaction=err_interaction, user=None)
    err_interaction.response.defer.assert_awaited_once_with()
    err_interaction.delete_original_response.assert_awaited_once_with()
    err_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Pre-deferred _validate_slash_target routes rejection through deferred notice instead of response.send_message
    pre_deferred_ix = _make_interaction(actor_id=222)
    pre_deferred_ix.response.is_done = MagicMock(return_value=True)
    self_target = _make_member(222, display_name="Alice")
    await handle_slash_adjust_fame(interaction=pre_deferred_ix, user=self_target, spec=SLASH_RAISE_FAME)
    pre_deferred_ix.response.send_message.assert_not_awaited()
    pre_deferred_ix.followup.send.assert_awaited_once_with("You cannot raise your own fame!", ephemeral=True)


async def test_handle_slash_fame_board_rejects_outside_guild_and_handles_load_errors():
    dm_interaction = _make_interaction(guild_id=None)
    with patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock()) as mock_load:
        await handle_slash_fame_board(interaction=dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_interaction.response.defer.assert_not_awaited()
    mock_load.assert_not_awaited()

    err_interaction = _make_interaction(guild_id=111)
    with patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_fame_board(interaction=err_interaction)
    err_interaction.response.defer.assert_awaited_once_with()
    err_interaction.delete_original_response.assert_awaited_once_with()
    err_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_handle_slash_fame_board_single_page_empty_and_fallback_omit_none_file():
    interaction = _make_interaction(guild_id=111)
    interaction.guild.name = "Test Guild"
    interaction.guild.icon = None
    page = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=15, delta=3),),
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
        total_count=1,
        total_pages=1,
    )
    profiles = {"333": ResolvedUserProfile(display_name="Bob")}
    loaded = FameBoardLoadResult(page=page, profiles=profiles, embed_color=EmbedColor.RED.hex_value)
    board_file = discord.File(io.BytesIO(b"png"), filename="fame_board_p1.png")
    payload = FameBoardPayload(embed=None, file=board_file)

    with (
        patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock(return_value=loaded)) as mock_load,
        patch("handlers.fame.slash.build_fame_board_payload", new=AsyncMock(return_value=payload)) as mock_payload,
    ):
        await handle_slash_fame_board(interaction=interaction)

    interaction.response.defer.assert_awaited_once_with()
    mock_load.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=interaction),
        page=0,
        page_size=FAME_BOARD_PAGE_SIZE,
    )
    mock_payload.assert_awaited_once_with(
        board_page=page,
        profiles=profiles,
        embed_color=EmbedColor.RED.hex_value,
        guild=interaction.guild,
    )
    interaction.followup.send.assert_awaited_once_with(file=board_file)
    assert "embed" not in interaction.followup.send.await_args.kwargs

    # Empty/fallback payload (file=None) omits 'file' kwarg so Webhook.send never receives file=None
    empty_interaction = _make_interaction(guild_id=111)
    empty_page = UserFameTotalsPage(entries=(), page=0, page_size=FAME_BOARD_PAGE_SIZE, total_count=0, total_pages=1)
    empty_loaded = FameBoardLoadResult(page=empty_page, profiles={}, embed_color=EmbedColor.AQUA.hex_value)
    empty_embed = build_fame_board_table_embed(entries=(), embed_color=EmbedColor.AQUA.hex_value)
    with (
        patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock(return_value=empty_loaded)),
        patch(
            "handlers.fame.slash.build_fame_board_payload",
            new=AsyncMock(return_value=FameBoardPayload(embed=empty_embed, file=None)),
        ),
    ):
        await handle_slash_fame_board(interaction=empty_interaction)
    empty_interaction.followup.send.assert_awaited_once_with(embed=empty_embed)
    assert "file" not in empty_interaction.followup.send.await_args.kwargs


async def test_handle_slash_fame_board_multipage_binds_view_and_stops_on_send_failure():
    sent_message = MagicMock(spec=discord.Message, id=777)
    interaction = _make_interaction(guild_id=111, followup_message=sent_message)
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
    profiles = {str(e.user_id): ResolvedUserProfile(display_name=f"Member{e.user_id}") for e in entries}
    loaded = FameBoardLoadResult(page=page, profiles=profiles, embed_color=EmbedColor.GREEN.hex_value)
    board_file = discord.File(io.BytesIO(b"png"), filename="fame_board_p1.png")
    payload = FameBoardPayload(embed=None, file=board_file)

    with (
        patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock(return_value=loaded)),
        patch("handlers.fame.slash.build_fame_board_payload", new=AsyncMock(return_value=payload)),
    ):
        await handle_slash_fame_board(interaction=interaction)

    interaction.followup.send.assert_awaited_once()
    send_kwargs = interaction.followup.send.await_args.kwargs
    assert "embed" not in send_kwargs
    assert send_kwargs["file"] is board_file
    assert send_kwargs["wait"] is True
    view = send_kwargs["view"]
    assert isinstance(view, FameBoardView)
    assert view.author_id == interaction.user.id
    assert view.board_page == page
    assert view.profiles == profiles
    assert view.embed_color == EmbedColor.GREEN.hex_value
    assert view.message is sent_message

    failing_interaction = _make_interaction(guild_id=111)
    failing_interaction.followup.send = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), "send failed")
    )
    with (
        patch("handlers.fame.slash.load_server_fame_board", new=AsyncMock(return_value=loaded)),
        patch("handlers.fame.slash.build_fame_board_payload", new=AsyncMock(return_value=payload)),
        patch.object(FameBoardView, "stop", autospec=True) as mock_stop,
        pytest.raises(discord.HTTPException),
    ):
        await handle_slash_fame_board(interaction=failing_interaction)
    mock_stop.assert_called_once()
