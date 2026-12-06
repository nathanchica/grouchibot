from collections.abc import Iterable
from typing import Literal

import discord

from db.models import ServerConfig
from db.validators import validate_fame_emoji_ids
from services.config.errors import (
    BlockedRoleSelfLockoutError,
    InvalidEmojiInputError,
    SameFameEmojiError,
    SelfLockoutError,
)
from utils.emoji import normalize_emoji
from utils.perms import has_any_role, has_member_role_data, is_server_admin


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


def would_block_caller(
    *,
    user: discord.User | discord.Member,
    proposed_blocked_role_ids: Iterable[str],
) -> bool:
    """Returns True if `user` holds any role in `proposed_blocked_role_ids`, failing closed if role data is missing."""
    if isinstance(proposed_blocked_role_ids, str | bytes):
        raise TypeError("role_ids must be an iterable of role ID strings, not a single string or bytes")
    role_ids = list(proposed_blocked_role_ids)
    if not role_ids:
        return False
    if not has_member_role_data(user=user):
        return True
    return has_any_role(user=user, role_ids=role_ids)


def ensure_not_self_blocked(
    *,
    user: discord.User | discord.Member,
    proposed_blocked_role_ids: Iterable[str],
) -> None:
    """Raises `BlockedRoleSelfLockoutError` if `user` holds any role in `proposed_blocked_role_ids`."""
    if would_block_caller(user=user, proposed_blocked_role_ids=proposed_blocked_role_ids):
        raise BlockedRoleSelfLockoutError()


def extract_custom_role_ids(*, roles: Iterable[discord.Role], guild_id: int) -> list[str]:
    """Filters out `@everyone` / default roles and returns custom role ID strings."""
    guild_id_str = str(guild_id)
    return [str(role.id) for role in roles if not role.is_default() and str(role.id) != guild_id_str]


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
