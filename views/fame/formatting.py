from collections.abc import Sequence
from typing import Final

import discord

from db import DEFAULT_EMBED_COLOR, FameSource
from services.fame.errors import (
    AlreadyGaveFameButtonError,
    BotTargetError,
    DuplicateFameActionError,
    FameError,
    SelfFameError,
)
from utils.text import escape_discord_text, format_english_list, normalize_single_line

FAME_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
FAME_ACTION_PROMPT: Final[str] = "-# Join in:"

_PLACEHOLDER_BOARD_DESCRIPTION: Final[str] = """
### 📈 Top henehoes
> **1.** <@123456789012345678> ` +42 `
> **2.** <@234567890123456789> ` +29 `
> **3.** <@345678901234567890> ` +12 `
> **4.** <@123456789012345678> ` +8 `
> **5.** <@234567890123456789> ` +6 `

### 📉 Top scammers
> **1.** <@456789012345678901> ` -29 `
> **2.** <@567890123456789012> ` -12 `
> **3.** <@678901234567890123> ` -4 `
> **4.** <@456789012345678901> ` -4 `
> **5.** <@567890123456789012> ` -3 `

### 🤝 Top fame sellers
> **1.** <@789012345678901234> gave out **55** fame
> **2.** <@890123456789012345> gave out **40** fame
> **3.** <@901234567890123456> gave out **32** fame
> **4.** <@456789012345678901> gave out **10** fame
> **5.** <@567890123456789012> gave out **5** fame
"""
_PLACEHOLDER_BOARD_IMAGE_URL: Final[str] = (
    "https://media.discordapp.net/attachments/1560956010074480730/1567828856189223053/image.png"
    "?ex=6af0e5a8&is=6aef9428&hm=3acfce7af3b1c8d84c2d590632d2058b65a4d674114e55fef7c94cdea5082502"
    "&=&format=webp&quality=lossless&width=512&height=289"
)


def format_target_mentions(*, targets: Sequence[discord.Member | discord.User]) -> str:
    """Formats one or more target user mentions as a natural English list."""
    if not targets:
        raise ValueError("targets must contain at least one target")
    return format_english_list(items=[target.mention for target in targets])


def format_action_headline(
    *,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.Member | discord.User],
    action_past: str,
) -> str:
    """Formats the shared fame action headline used in embeds and layout cards."""
    targets_text = format_target_mentions(targets=targets)
    return f"{actor.mention} has {action_past} {targets_text}'s level of fame!"


def format_action_prompt(
    *,
    actor: discord.User | discord.Member,
    include_actor: bool = False,
) -> str:
    """Formats the join-in prompt displayed above the Give fame button."""
    if include_actor:
        return f"-# Join in (includes {actor.mention}):"
    return FAME_ACTION_PROMPT


def format_action_message(message: str) -> str:
    """Formats an optional user fame message as an escaped single-line quoted heading."""
    normalized = normalize_single_line(text=message)
    if not normalized:
        return ""
    escaped = escape_discord_text(text=normalized)
    return f'### "{escaped}"'


def format_give_fame_success_message(
    *,
    target_ids: Sequence[str | int],
    action_past: str = "raised",
) -> str:
    """Formats the confirmation message shown after giving fame via a fame card button."""
    unique_target_ids = list(dict.fromkeys(str(target_id) for target_id in target_ids))
    if not unique_target_ids:
        raise ValueError("target_ids must contain at least one target user ID")
    targets_text = format_english_list(items=[f"<@{target_id}>" for target_id in unique_target_ids])
    return f"You have {action_past} {targets_text}'s level of fame."


def format_fame_error_message(*, error: FameError) -> str:
    """Formats a user-facing error message for expected fame domain rule rejections."""
    if isinstance(error, SelfFameError):
        return f"You cannot {error.action} your own fame!"
    if isinstance(error, BotTargetError):
        target_label = "a system account" if error.is_system else "a bot"
        return f"You cannot {error.action} fame for {target_label}!"
    if isinstance(error, AlreadyGaveFameButtonError):
        return "You already gave fame when running this command!"
    if isinstance(error, DuplicateFameActionError):
        if error.source == FameSource.GIVE_FAME_BUTTON:
            if len(error.target_ids) == 1:
                return f"You have already used this button to give fame to <@{error.target_ids[0]}>!"
            return "You have already used this button to give fame!"
        if len(error.target_ids) == 1:
            return f"You have already performed this fame action for <@{error.target_ids[0]}>!"
        return "You have already performed this fame action!"
    raise TypeError(f"Unsupported fame error type: {type(error).__name__}")


def build_fame_action_embed(
    *,
    actor: discord.User | discord.Member,
    target: discord.Member,
    action_past: str,
    new_total: int,
    embed_color: int = FAME_EMBED_COLOR,
) -> discord.Embed:
    """Constructs an embed notification for admin fame updates."""
    headline = format_action_headline(actor=actor, targets=[target], action_past=action_past)
    embed = discord.Embed(
        description=f"{headline}\n\n**{target.display_name}**'s fame level is now `{new_total}`.",
        color=embed_color,
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    return embed


def build_fame_check_embed(
    *,
    target: discord.Member | discord.User,
    total_fame: int,
    embed_color: int = FAME_EMBED_COLOR,
) -> discord.Embed:
    """Constructs the embed displaying a member's current fame level."""
    embed = discord.Embed(
        title=target.display_name,
        url=f"https://discord.com/users/{target.id}",
        color=embed_color,
    )
    embed.add_field(name="Fame", value=f"`{total_fame}`", inline=True)
    embed.set_thumbnail(url=target.display_avatar.url)
    return embed


def build_fame_board_embed(*, embed_color: int = FAME_EMBED_COLOR) -> discord.Embed:
    """Constructs the placeholder fame report embed."""
    embed = discord.Embed(
        title="Aqua Fame Report for Oct 31 - Nov 07",
        description=_PLACEHOLDER_BOARD_DESCRIPTION,
        color=embed_color,
    )
    embed.set_image(url=_PLACEHOLDER_BOARD_IMAGE_URL)
    return embed
