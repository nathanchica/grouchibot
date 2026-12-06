from collections.abc import Iterable
from typing import Literal

import discord

from db.models import ServerConfig
from db.validators import validate_fame_emoji_ids
from services.common import is_role_at_or_above
from services.config.errors import (
    InvalidEmojiInputError,
    InvalidPartyDividerRoleError,
    SameFameEmojiError,
    SelfLockoutError,
)
from utils.emoji import normalize_emoji
from utils.perms import is_server_admin


def would_lock_out_admin(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> bool:
    """Returns True if applying `proposed_role_ids` would revoke the caller's own admin access."""
    return not is_server_admin(user=user, admin_role_ids=proposed_role_ids)


def ensure_not_self_lockout(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> None:
    """Raises `SelfLockoutError` if applying `proposed_role_ids` would revoke `user`'s admin access."""
    if would_lock_out_admin(user=user, proposed_role_ids=proposed_role_ids):
        raise SelfLockoutError()


def extract_custom_admin_role_ids(*, roles: Iterable[discord.Role], guild_id: int) -> list[str]:
    """Filters out `@everyone` / default roles and returns custom role ID strings."""
    guild_id_str = str(guild_id)
    return [str(role.id) for role in roles if not role.is_default() and str(role.id) != guild_id_str]


def validate_party_divider_role(
    *,
    role: discord.Role | None,
    guild: discord.Guild,
) -> str | None:
    """Validates an optional party divider role against `@everyone` and bot role hierarchy."""
    if role is None:
        return None
    role_id_str = str(role.id)
    if getattr(role, "is_default", lambda: False)() or role_id_str == str(guild.id):
        raise InvalidPartyDividerRoleError(reason="everyone_role", role_id=role_id_str)

    bot_member = getattr(guild, "me", None)
    bot_top = getattr(bot_member, "top_role", None) if bot_member is not None else None
    if bot_top is None:
        raise InvalidPartyDividerRoleError(reason="bot_member_missing", role_id=role_id_str)

    if is_role_at_or_above(role=role, other=bot_top):
        bot_top_is_default = getattr(bot_top, "is_default", lambda: False)() or str(bot_top.id) == str(guild.id)
        raise InvalidPartyDividerRoleError(
            reason="above_bot_role",
            role_id=role_id_str,
            bot_top_role_id=str(bot_top.id),
            bot_top_role_is_default=bot_top_is_default,
        )
    return role_id_str


def validate_emoji_input(
    *,
    raw: str | None,
    guild: discord.Guild | None,
    field_name: str,
) -> str | None:
    """Validates an optional emoji input and ensures custom emojis belong to `guild`."""
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        parsed = normalize_emoji(stripped, field_name=field_name)
    except ValueError as err:
        is_shortcode = stripped.startswith(":") and stripped.endswith(":") and len(stripped) > 2
        raise InvalidEmojiInputError(
            reason="invalid_format",
            raw_value=stripped,
            is_shortcode=is_shortcode,
        ) from err

    if parsed.isdigit() and guild is not None and guild.get_emoji(int(parsed)) is None:
        raise InvalidEmojiInputError(
            reason="external_emoji",
            raw_value=parsed,
        )
    return parsed


def build_updated_fame_emojis(
    *,
    config: ServerConfig,
    field: Literal["fame", "defame"],
    emoji_value: str | None,
) -> tuple[str | None, str | None]:
    """Computes the updated `(fame_emoji_id, defame_emoji_id)` pair and enforces distinctness."""
    new_fame = emoji_value if field == "fame" else config.fame_emoji_id
    new_defame = emoji_value if field == "defame" else config.defame_emoji_id
    try:
        return validate_fame_emoji_ids(fame_emoji_id=new_fame, defame_emoji_id=new_defame)
    except ValueError as err:
        raise SameFameEmojiError() from err
