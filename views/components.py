import logging
from collections.abc import Callable, Sequence
from typing import Final

import discord
from pydantic import ValidationError

from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice
from utils.validation import is_strict_int
from views.formatting import format_pagination_footer, require_positive_int

logger = logging.getLogger(__name__)

MAX_DISCORD_SELECT_OPTIONS: Final[int] = 25
MAX_DISCORD_ALLOWED_USER_MENTIONS: Final[int] = 100


async def send_modal_validation_error_notice[ErrT](
    *,
    interaction: discord.Interaction,
    modal_name: str,
    error: ValidationError,
    map_error: Callable[[ValidationError], tuple[ErrT, ...] | None],
    format_errors: Callable[[Sequence[ErrT]], str],
    deferred_mode: DeferredNoticeMode,
) -> None:
    """Sends a formatted ephemeral notice for mapped modal `ValidationError`s, or logs and falls back."""
    mapped_errors = map_error(error)
    if mapped_errors:
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=format_errors(mapped_errors),
            deferred_mode=deferred_mode,
        )
        return
    # Log unmapped validation failures as errors because they indicate a programmer bug, not user input.
    logger.error(
        "Unexpected validation error submitting modal %s in server %s",
        modal_name,
        getattr(interaction.guild, "id", None),
        exc_info=error,
    )
    await send_deferred_ephemeral_notice(
        interaction=interaction,
        message=GENERIC_ERROR,
        deferred_mode=deferred_mode,
    )


async def edit_view_from_interaction(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    attachments: Sequence[discord.Attachment | discord.File] | None = None,
) -> None:
    """Updates the source message of a component or modal interaction with `view` without pinging.

    Pass `attachments=[]` when replacing a Components V2 message that previously held `discord.ui.File`
    items so Discord clears the removed attachment instead of returning `400 Bad Request`.
    """
    if interaction.response.is_done() is True:
        if attachments is not None:
            await interaction.edit_original_response(
                view=view,
                attachments=attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    elif attachments is not None:
        await interaction.response.edit_message(
            view=view,
            attachments=attachments,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.edit_message(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def safe_edit_layout_view(
    *,
    view: discord.ui.LayoutView,
    is_ephemeral: bool,
    message: discord.Message | None,
    interaction: discord.Interaction | None,
    context_label: str,
    attachments: Sequence[discord.Attachment | discord.File] | None = None,
) -> None:
    """Updates a public message or ephemeral original interaction response, ignoring Discord HTTP errors.

    Pass `attachments=[]` when replacing a Components V2 message that previously held `discord.ui.File`
    items so Discord clears the removed attachment instead of returning `400 Bad Request`.
    """
    if not is_ephemeral and message is not None:
        try:
            if attachments is not None:
                await message.edit(
                    view=view,
                    attachments=attachments,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit %s message %s", context_label, getattr(message, "id", None))
        return

    if interaction is None:
        return
    try:
        if attachments is not None:
            await interaction.edit_original_response(
                view=view,
                attachments=attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.HTTPException):
        logger.debug("Could not edit %s original response", context_label)


def build_user_allowed_mentions(
    *,
    user_ids: Sequence[int],
    max_mentions: int = MAX_DISCORD_ALLOWED_USER_MENTIONS,
) -> discord.AllowedMentions:
    """Builds a user-only `AllowedMentions` allowlist capped at `max_mentions` (Discord max 100)."""
    require_positive_int(value=max_mentions, name="max_mentions")
    if max_mentions > MAX_DISCORD_ALLOWED_USER_MENTIONS:
        raise ValueError(f"max_mentions cannot exceed {MAX_DISCORD_ALLOWED_USER_MENTIONS}")
    deduped = tuple(dict.fromkeys(user_ids))[:max_mentions]
    if not deduped:
        return discord.AllowedMentions.none()
    return discord.AllowedMentions(
        users=[discord.Object(id=uid) for uid in deduped],
        roles=False,
        everyone=False,
        replied_user=False,
    )


def build_default_channel_values(*, channel_id: int | None) -> list[discord.SelectDefaultValue]:
    """Builds the default selection list for a Discord `ChannelSelect` from a persisted channel ID."""
    if channel_id is None:
        return []
    # Pass the ID directly without checking the guild cache so uncached private or archived threads stay selected.
    return [discord.SelectDefaultValue(id=channel_id, type=discord.SelectDefaultValueType.channel)]


def build_default_role_values(
    *,
    role_ids: Sequence[int | str],
    guild: discord.Guild | None,
    limit: int = MAX_DISCORD_SELECT_OPTIONS,
) -> list[discord.SelectDefaultValue]:
    """Builds up to `limit` default role selections while filtering out roles deleted from `guild`."""
    defaults: list[discord.SelectDefaultValue] = []
    for role_id in role_ids:
        if is_strict_int(role_id):
            numeric_id = role_id
        elif isinstance(role_id, str) and role_id.isascii() and role_id.isdigit():
            numeric_id = int(role_id)
        else:
            continue
        if guild is not None and guild.get_role(numeric_id) is None:
            continue
        defaults.append(discord.SelectDefaultValue(id=numeric_id, type=discord.SelectDefaultValueType.role))
        if len(defaults) >= limit:
            break
    return defaults


def build_paginated_card_items(
    *,
    header_text: str,
    body_text: str,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
    action_row: discord.ui.ActionRow | None = None,
    action_rows: Sequence[discord.ui.ActionRow] = (),
    show_footer_when_empty: bool = False,
    extra_footer_lines: Sequence[str] = (),
) -> list[discord.ui.Item]:
    """Builds the ordered Components V2 container items for a paginated card."""
    if action_row is not None and action_rows:
        raise ValueError("Cannot specify both action_row and action_rows")
    if isinstance(extra_footer_lines, str | bytes):
        raise ValueError("extra_footer_lines must be a sequence of strings")

    items: list[discord.ui.Item] = [
        discord.ui.TextDisplay(header_text),
        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        discord.ui.TextDisplay(body_text),
    ]
    footer_lines: list[str] = []
    if total_count > 0 or show_footer_when_empty:
        footer_lines.append(
            format_pagination_footer(
                page=page,
                total_pages=total_pages,
                total_count=total_count,
                singular=singular,
                plural=plural,
            )
        )
    for extra_line in extra_footer_lines:
        cleaned = extra_line.strip()
        if cleaned:
            footer_lines.append(cleaned)
    if footer_lines:
        items.append(discord.ui.TextDisplay("\n".join(footer_lines)))
    resolved_rows = (action_row,) if action_row is not None else tuple(action_rows)
    if resolved_rows:
        items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                *resolved_rows,
            )
        )
    return items
