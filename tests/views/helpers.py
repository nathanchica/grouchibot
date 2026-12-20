"""Shared specced Discord mock builders and assertion helpers for view tests."""

from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock

import discord
from PIL import Image

from utils.interactions import DeferredNoticeMode
from utils.types import UNSET, UnsetType


def make_mock_message(
    *,
    message_id: int = 500,
    guild: discord.Guild | None = None,
    content: str = "",
    embeds: Sequence[discord.Embed] | None = None,
    edit: AsyncMock | None = None,
    remove_reaction: AsyncMock | None = None,
) -> MagicMock:
    """Returns a specced `discord.Message` mock with an async `edit` method and explicit fields."""
    message = MagicMock(spec=discord.Message)
    message.id = message_id
    message.guild = guild
    message.content = content
    message.embeds = list(embeds) if embeds is not None else []
    message.edit = edit if edit is not None else AsyncMock()
    if remove_reaction is not None:
        message.remove_reaction = remove_reaction
    return message


def make_view_interaction(
    *,
    guild: discord.Guild | UnsetType | None = UNSET,
    guild_id: int | None = 1,
    user: discord.Member | discord.User | None = None,
    user_id: int = 100,
    display_name: str | None = None,
    client: object = UNSET,
    channel: object = UNSET,
    message: object | None = None,
    original_response: discord.Message | None = None,
    response_done: bool = False,
) -> MagicMock:
    """Returns a specced `discord.Interaction` mock with specced `response` and `followup` sub-mocks."""
    interaction = MagicMock(spec=discord.Interaction)

    # Resolve guild and guild_id so explicit None simulates a DM while omitted builds a default guild mock.
    if isinstance(guild, UnsetType):
        if guild_id is not None:
            default_guild = MagicMock(spec=discord.Guild)
            default_guild.id = guild_id
            default_guild.name = "Test Guild"
            default_guild.icon = None
            default_guild.get_role = MagicMock(return_value=None)
            default_guild.get_emoji = MagicMock(return_value=None)
            interaction.guild = default_guild
            interaction.guild_id = guild_id
        else:
            interaction.guild = None
            interaction.guild_id = None
    else:
        interaction.guild = guild
        interaction.guild_id = guild.id if guild is not None else None

    # Build a specced member mock when callers do not supply a custom user.
    if user is None:
        default_user = MagicMock(spec=discord.Member)
        default_user.id = user_id
        default_user.display_name = display_name if display_name is not None else f"User{user_id}"
        avatar = MagicMock(spec=discord.Asset)
        avatar.url = f"https://cdn.example/{user_id}.png"
        default_user.display_avatar = avatar
        interaction.user = default_user
    else:
        interaction.user = user

    interaction.client = MagicMock(spec=discord.Client) if isinstance(client, UnsetType) else client
    interaction.channel = MagicMock(spec=discord.TextChannel) if isinstance(channel, UnsetType) else channel
    interaction.message = message

    # Wire response.is_done as a strict bool that flips to True once response.defer() is awaited.
    response = MagicMock(spec=discord.InteractionResponse)
    is_done = MagicMock(return_value=response_done)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response.is_done = is_done
    response.defer = AsyncMock(side_effect=_defer)
    response.send_message = AsyncMock()
    response.edit_message = AsyncMock()
    response.send_modal = AsyncMock()
    interaction.response = response

    followup = MagicMock(spec=discord.Webhook)
    followup.send = AsyncMock()
    followup.edit_message = AsyncMock()
    interaction.followup = followup

    orig_msg = make_mock_message(message_id=777) if original_response is None else original_response
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.original_response = AsyncMock(return_value=orig_msg)
    return interaction


async def defer_auth_ok(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
    **_kwargs: object,
) -> bool:
    """AsyncMock side_effect that defers `interaction` according to `deferred_mode` and returns True."""
    if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await interaction.response.defer(ephemeral=True, thinking=True)
    elif deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
        await interaction.response.defer(thinking=True)
    elif deferred_mode is DeferredNoticeMode.MESSAGE_UPDATE:
        await interaction.response.defer()
    return True


def assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    """Asserts a single awaited view edit targeting `expected_view` with all mention pings disabled."""
    mock_edit.assert_awaited_once()
    assert mock_edit.await_args is not None
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert allowed.to_dict() == {"parse": []}


def rgba_pixel(img: Image.Image, *, x: int, y: int) -> tuple[int, int, int, int]:
    """Reads an RGBA pixel at `(x, y)` and verifies it is a 4-channel integer tuple."""
    pixel = img.getpixel((x, y))
    assert isinstance(pixel, tuple) and len(pixel) == 4
    r, g, b, a = pixel
    return (r, g, b, a)
