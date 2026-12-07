import re
from collections.abc import Iterable

import emoji

from data.common.errors import RoleOverlapError
from data.common.validators import normalize_snowflakes, validate_str_enum
from data.config.constants import EmbedColor

_CUSTOM_EMOJI_TAG_RE = re.compile(r"^<a?:[A-Za-z0-9_]+:(?P<id>[0-9]+)>$")


def validate_embed_color(value: object) -> EmbedColor:
    """Validates and normalizes an embed color preset name or enum to `EmbedColor`."""
    return validate_str_enum(value, enum_cls=EmbedColor, field_name="embed_color")


def normalize_config_role_ids(
    role_ids: Iterable[object],
    *,
    max_roles: int,
    param_name: str,
) -> list[int]:
    """Validates, deduplicates, and enforces max count on server config role IDs."""
    normalized = normalize_snowflakes(role_ids, field_name="role_id", param_name=param_name)
    if len(normalized) > max_roles:
        raise ValueError(f"{param_name} cannot exceed {max_roles} roles")
    return normalized


def ensure_disjoint_roles(
    *,
    admin_role_ids: Iterable[int],
    blocked_role_ids: Iterable[int],
) -> None:
    """Raises `RoleOverlapError` when any role ID appears in both `admin_role_ids` and `blocked_role_ids`."""
    if set(admin_role_ids) & set(blocked_role_ids):
        raise RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap")


def is_single_unicode_emoji(value: str) -> bool:
    """Returns True when `value` represents a single standard Unicode emoji sequence."""
    if not value or "\ufe0f\ufe0f" in value or "\ufe0e" in value:
        return False
    if emoji.is_emoji(value):
        candidate = value
    elif len(value) >= 2 and value.endswith("\ufe0f") and value[-2] not in ("\ufe0f", "\ufe0e", "\u20e3"):
        candidate = value[:-1]
    else:
        return False
    meta = emoji.EMOJI_DATA.get(candidate)
    return meta is not None and meta.get("status") != emoji.STATUS["component"]


def emoji_comparison_key(value: str) -> str:
    """Normalizes variation selectors so visually identical Unicode emojis compare equal."""
    return value.replace("\ufe0f", "").replace("\ufe0e", "")


def normalize_emoji(value: object, *, field_name: str = "emoji") -> str:
    """Validates and normalizes a custom emoji ID, `<a?:name:id>` tag, or standard Unicode emoji."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError(f"{field_name} must be a valid emoji string or custom emoji ID")

    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"{field_name} must be a positive custom emoji ID")
        return str(value)

    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty emoji or custom emoji ID")

    if normalized.isascii() and normalized.isdigit():
        if int(normalized) <= 0:
            raise ValueError(f"{field_name} must be a positive custom emoji ID")
        return normalized

    tag_match = _CUSTOM_EMOJI_TAG_RE.match(normalized)
    if tag_match is not None:
        emoji_id = tag_match.group("id")
        if int(emoji_id) <= 0:
            raise ValueError(f"{field_name} must be a positive custom emoji ID")
        return emoji_id

    if is_single_unicode_emoji(normalized):
        return normalized

    raise ValueError(f"{field_name} must be a standard Unicode emoji, custom emoji ID, or <:name:id> tag")


def normalize_optional_emoji(value: object, *, field_name: str = "emoji") -> str | None:
    """Validates and normalizes an optional emoji, returning `None` if unset."""
    if value is None:
        return None
    return normalize_emoji(value, field_name=field_name)


def ensure_distinct_fame_emojis(
    *,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
) -> None:
    """Raises `ValueError` if both emojis are configured and resolve to the same comparison key."""
    if (
        fame_emoji_id is not None
        and defame_emoji_id is not None
        and emoji_comparison_key(fame_emoji_id) == emoji_comparison_key(defame_emoji_id)
    ):
        raise ValueError("fame_emoji_id and defame_emoji_id must be different")
