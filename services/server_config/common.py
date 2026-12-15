from collections.abc import Iterable
from typing import Literal

import discord

from data.common.validators import MAX_BIGINT
from data.server_config.models import ServerConfig
from services.common import is_role_at_or_above
from services.server_config.errors import ServerConfigError
from utils.emoji import emoji_comparison_key, normalize_emoji, normalize_optional_emoji
from utils.perms import has_any_role, is_server_admin


def normalize_role_ids(*, role_ids: Iterable[int | str]) -> list[int]:
    """Validates and deduplicates Discord role IDs into positive integer snowflakes preserving order."""
    if isinstance(role_ids, str | bytes):
        raise TypeError("role_ids must be an iterable of role IDs, not a single string or bytes")
    normalized: list[int] = []
    seen: set[int] = set()
    for raw_id in role_ids:
        if isinstance(raw_id, bool):
            raise ValueError(f"Invalid role ID {raw_id!r}")
        if isinstance(raw_id, int):
            numeric_id = raw_id
        elif isinstance(raw_id, str):
            stripped = raw_id.strip()
            if not (stripped and stripped.isascii() and stripped.isdigit()):
                raise ValueError(f"Invalid role ID {raw_id!r}")
            numeric_id = int(stripped)
        else:
            raise ValueError(f"Invalid role ID {raw_id!r}")
        if numeric_id <= 0 or numeric_id > MAX_BIGINT:
            raise ValueError(f"Invalid role ID {raw_id!r}")
        if numeric_id not in seen:
            seen.add(numeric_id)
            normalized.append(numeric_id)
    return normalized


def ensure_distinct_fame_emojis(*, fame_emoji_id: str | None, defame_emoji_id: str | None) -> None:
    """Raises `ValueError` when non-None `fame_emoji_id` and `defame_emoji_id` match visually."""
    if (
        fame_emoji_id is not None
        and defame_emoji_id is not None
        and emoji_comparison_key(fame_emoji_id) == emoji_comparison_key(defame_emoji_id)
    ):
        raise ValueError("fame_emoji_id and defame_emoji_id must be different")


def validate_fame_emoji_ids(
    *,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
) -> tuple[str | None, str | None]:
    """Normalizes optional fame/defame emoji values and enforces that they are distinct."""
    norm_fame = normalize_optional_emoji(fame_emoji_id, field_name="fame_emoji_id")
    norm_defame = normalize_optional_emoji(defame_emoji_id, field_name="defame_emoji_id")
    ensure_distinct_fame_emojis(fame_emoji_id=norm_fame, defame_emoji_id=norm_defame)
    return norm_fame, norm_defame


def would_lock_out_admin(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[int | str],
) -> bool:
    """Returns True if applying `proposed_role_ids` would revoke the caller's own admin access."""
    return not is_server_admin(user=user, admin_role_ids=proposed_role_ids)


def ensure_not_self_lockout(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[int | str],
) -> None:
    """Raises `ServerConfigError` (`SELF_LOCKOUT`) if `proposed_role_ids` would revoke `user`'s admin access."""
    if would_lock_out_admin(user=user, proposed_role_ids=proposed_role_ids):
        raise ServerConfigError.self_lockout()


def extract_custom_admin_role_ids(*, roles: Iterable[discord.Role], guild_id: int) -> list[int]:
    """Filters out `@everyone` / default roles and returns custom role ID integers."""
    return [role.id for role in roles if not role.is_default() and role.id != guild_id]


def extract_blocked_role_ids(*, roles: Iterable[discord.Role], guild_id: int) -> list[int]:
    """Validates selected blocked roles (rejecting `@everyone`) and returns deduplicated role ID integers."""
    raw_ids: list[int] = []
    for role in roles:
        if getattr(role, "is_default", lambda: False)() or role.id == guild_id:
            raise ServerConfigError.blocked_everyone_role(role_id=role.id)
        raw_ids.append(role.id)
    return normalize_role_ids(role_ids=raw_ids)


def ensure_not_blocking_self(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[int | str],
) -> None:
    """Raises `ServerConfigError` (`BLOCKED_SELF_ROLE`) if `proposed_role_ids` includes any role held by `user`."""
    held_ids = [
        rid for rid in normalize_role_ids(role_ids=proposed_role_ids) if has_any_role(user=user, role_ids=(rid,))
    ]
    if held_ids:
        raise ServerConfigError.blocked_self_role(role_ids=held_ids)


def validate_party_divider_role(
    *,
    role: discord.Role | None,
    guild: discord.Guild,
) -> int | None:
    """Validates an optional party divider role against `@everyone` and bot role hierarchy."""
    if role is None:
        return None
    if getattr(role, "is_default", lambda: False)() or role.id == guild.id:
        raise ServerConfigError.divider_everyone_role(role_id=role.id)

    bot_member = getattr(guild, "me", None)
    bot_top = getattr(bot_member, "top_role", None) if bot_member is not None else None
    if bot_top is None:
        raise ServerConfigError.divider_bot_member_missing(role_id=role.id)

    if is_role_at_or_above(role=role, other=bot_top):
        bot_top_is_default = getattr(bot_top, "is_default", lambda: False)() or bot_top.id == guild.id
        raise ServerConfigError.divider_above_bot_role(
            role_id=role.id,
            bot_top_role_id=bot_top.id,
            bot_top_role_is_default=bot_top_is_default,
        )
    return role.id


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
        raise ServerConfigError.emoji_invalid_format(
            raw_value=stripped,
            is_shortcode=is_shortcode,
        ) from err

    if parsed.isdigit() and guild is not None and guild.get_emoji(int(parsed)) is None:
        raise ServerConfigError.emoji_external(raw_value=parsed)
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
        raise ServerConfigError.same_fame_emoji() from err
