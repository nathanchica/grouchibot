import math
from collections.abc import Mapping, Sequence
from typing import Final, assert_never

import discord

from db.constants import DEFAULT_EMBED_COLOR, FameSource
from db.fame import FameBoardEntry
from services.errors import CommonErrorCode, EmptyErrorContext
from services.fame.errors import FameError, FameErrorCode, FameErrorContext
from utils.constants import GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from utils.text import (
    escape_discord_text,
    format_english_list,
    normalize_single_line,
)

FAME_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
FAME_ACTION_PROMPT: Final[str] = "-# Join in:"
FAME_BOARD_PAGE_SIZE: Final[int] = 25
MAX_FAME_BOARD_NAME_LENGTH: Final[int] = 16
MAX_EMBED_FIELD_VALUE_LENGTH: Final[int] = 1024
# Trailing em-spaces terminated by ZWSP keep Discord from shrinking inline columns to fit short text.
_BOARD_NAME_HEADER: Final[str] = f"Name{'\u2003' * 8}\u200b"
_BOARD_FAME_HEADER: Final[str] = f"Fame{'\u2003' * 8}\u200b"
_BOARD_DELTA_HEADER: Final[str] = f"Past 7 Days{'\u2003' * 5}\u200b"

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
    if not isinstance(error, FameError):
        raise TypeError(f"Unsupported fame error: {type(error).__name__}")

    if error.code is CommonErrorCode.GUILD_ONLY:
        if not isinstance(error.context, EmptyErrorContext):
            raise TypeError(f"Unsupported fame error: {type(error).__name__} ({error.code!r})")
        return GUILD_ONLY_ERROR

    if not isinstance(error.code, FameErrorCode) or not isinstance(error.context, FameErrorContext):
        raise TypeError(f"Unsupported fame error: {type(error).__name__} ({error.code!r})")

    ctx = error.context
    match error.code:
        case FameErrorCode.PARSE_MISSING_TARGETS:
            return "Please mention at least one user (e.g. `@user`)."
        case FameErrorCode.PARSE_TOO_MANY_TARGETS:
            if ctx.max_targets is None:
                raise ValueError("max_targets is required for too_many_targets errors")
            return f"You can only {ctx.action} fame for up to {ctx.max_targets} users at once."
        case FameErrorCode.PARSE_ROLE_TARGET:
            target_phrase = "a user" if ctx.action == "check" else "individual users"
            return f"You cannot {ctx.action} fame for a role! Please mention {target_phrase} instead."
        case FameErrorCode.PARSE_MASS_MENTION_TARGET:
            target_phrase = "a user" if ctx.action == "check" else "individual users"
            return f"You cannot {ctx.action} fame for `@everyone` or `@here`! Please mention {target_phrase} instead."
        case FameErrorCode.PARSE_MISSING_CHECK_TARGET:
            return "Please mention a user to check (Usage: `fame check @user`)."
        case FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS:
            return "Please mention only one user to check (Usage: `fame check @user`)."
        case FameErrorCode.PARSE_INVALID_CHECK_USAGE:
            return "Usage: `fame check @user`"
        case FameErrorCode.PARSE_INVALID_BOARD_USAGE:
            return "Usage: `fame board`"
        case FameErrorCode.MEMBER_NOT_FOUND:
            return f"Could not find server member <@{ctx.user_id}>."
        case FameErrorCode.MESSAGE_TOO_LONG:
            max_len = ctx.max_length if ctx.max_length is not None else MAX_FAME_MESSAGE_LENGTH
            return f"Message must be {max_len} characters or fewer."
        case FameErrorCode.MESSAGE_CONTAINS_URL_OR_INVITE:
            return "Message cannot contain links or server invites."
        case FameErrorCode.SELF_FAME:
            return f"You cannot {ctx.action} your own fame!"
        case FameErrorCode.BOT_TARGET:
            target_label = "a system account" if ctx.is_system else "a bot"
            return f"You cannot {ctx.action} fame for {target_label}!"
        case FameErrorCode.ALREADY_GAVE_BUTTON:
            return "You already gave fame when running this command!"
        case FameErrorCode.DUPLICATE_ACTION:
            if ctx.source == FameSource.GIVE_FAME_BUTTON:
                if len(ctx.target_ids) == 1:
                    return f"You have already used this button to give fame to <@{ctx.target_ids[0]}>!"
                return "You have already used this button to give fame!"
            if len(ctx.target_ids) == 1:
                return f"You have already performed this fame action for <@{ctx.target_ids[0]}>!"
            return "You have already performed this fame action!"
        case _:
            assert_never(error.code)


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


def format_fame_delta(*, delta: int) -> str:
    """Formats a 7-day fame delta with an explicit `+` sign when positive."""
    if delta > 0:
        return f"+{delta}"
    return str(delta)


def format_fame_profile_link(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_FAME_BOARD_NAME_LENGTH,
) -> str:
    """Formats a clickable markdown profile link `[display_name](https://discord.com/users/{id})`."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    label = normalized if normalized is not None else f"User {user_id}"
    if len(label) > max_length:
        label = f"{label[: max_length - 1]}…" if max_length > 1 else "…"
    escaped_label = escape_discord_text(text=label, escape_brackets=True)
    return f"[{escaped_label}](https://discord.com/users/{user_id})"


def _apply_board_guild_author(*, embed: discord.Embed, guild: discord.Guild | None) -> None:
    """Sets the fame board author header with the server name and icon when available."""
    raw_name = getattr(guild, "name", None) if guild is not None else None
    guild_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    if guild_name is None:
        embed.set_author(name="Fame Board")
        return

    icon = getattr(guild, "icon", None)
    raw_icon_url = getattr(icon, "url", None) if icon is not None else None
    icon_url = raw_icon_url.strip() if isinstance(raw_icon_url, str) and raw_icon_url.strip() else None
    embed.set_author(name=f"Fame Board for {guild_name}", icon_url=icon_url)


def build_fame_board_table_embed(
    *,
    entries: Sequence[FameBoardEntry],
    display_names: Mapping[str, str] | None = None,
    embed_color: int = FAME_EMBED_COLOR,
    guild: discord.Guild | None = None,
    page: int = 0,
    page_size: int = FAME_BOARD_PAGE_SIZE,
    total_count: int | None = None,
) -> discord.Embed:
    """Builds an Embed displaying a 3-column paginated table of fame levels and 7-day deltas."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if total_count is not None and total_count < 0:
        raise ValueError("total_count must be non-negative")

    resolved_total_count = len(entries) if total_count is None else total_count
    if resolved_total_count == 0 or not entries:
        embed = discord.Embed(
            description="No fame has been recorded in this server yet.",
            color=embed_color,
        )
        _apply_board_guild_author(embed=embed, guild=guild)
        return embed

    total_pages = max(1, math.ceil(resolved_total_count / page_size))
    clamped_page = max(0, min(page, total_pages - 1))
    if total_count is None:
        start = clamped_page * page_size
        end = start + page_size
        page_entries = entries[start:end]
    else:
        page_entries = entries[:page_size]

    name_lookup = display_names or {}
    chunks: list[tuple[list[str], list[str], list[str]]] = []
    col_names: list[str] = []
    col_fames: list[str] = []
    col_deltas: list[str] = []
    names_len = 0
    fames_len = 0
    deltas_len = 0

    for entry in page_entries:
        name_cell = format_fame_profile_link(
            user_id=entry.user_id,
            display_name=name_lookup.get(entry.user_id),
        )
        fame_cell = str(entry.total_fame)
        delta_cell = format_fame_delta(delta=entry.delta_7d)

        sep = 1 if col_names else 0
        if col_names and (
            names_len + sep + len(name_cell) > MAX_EMBED_FIELD_VALUE_LENGTH
            or fames_len + sep + len(fame_cell) > MAX_EMBED_FIELD_VALUE_LENGTH
            or deltas_len + sep + len(delta_cell) > MAX_EMBED_FIELD_VALUE_LENGTH
        ):
            chunks.append((col_names, col_fames, col_deltas))
            col_names, col_fames, col_deltas = [], [], []
            names_len = fames_len = deltas_len = 0
            sep = 0

        col_names.append(name_cell)
        col_fames.append(fame_cell)
        col_deltas.append(delta_cell)
        names_len += sep + len(name_cell)
        fames_len += sep + len(fame_cell)
        deltas_len += sep + len(delta_cell)

    if col_names:
        chunks.append((col_names, col_fames, col_deltas))

    embed = discord.Embed(color=embed_color)
    _apply_board_guild_author(embed=embed, guild=guild)
    for chunk_index, (chunk_names, chunk_fames, chunk_deltas) in enumerate(chunks):
        headers = (
            (_BOARD_NAME_HEADER, _BOARD_FAME_HEADER, _BOARD_DELTA_HEADER)
            if chunk_index == 0
            else ("\u200b", "\u200b", "\u200b")
        )
        embed.add_field(name=headers[0], value="\n".join(chunk_names), inline=True)
        embed.add_field(name=headers[1], value="\n".join(chunk_fames), inline=True)
        embed.add_field(name=headers[2], value="\n".join(chunk_deltas), inline=True)

    noun = "user" if resolved_total_count == 1 else "users"
    if total_pages > 1:
        embed.set_footer(text=f"Page {clamped_page + 1} of {total_pages} • {resolved_total_count} {noun}")
    else:
        embed.set_footer(text=f"{resolved_total_count} {noun}")
    return embed
