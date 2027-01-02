"""Pure role-ID, overlap, and emoji invariants for server configuration."""

from collections.abc import Iterable
from typing import Literal

from domain.server_config.errors import ServerConfigError
from utils.constants import MAX_BIGINT
from utils.emoji import emoji_comparison_key, normalize_emoji, normalize_optional_emoji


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
        else:
            stripped = raw_id.strip()
            if not (stripped and stripped.isascii() and stripped.isdigit()):
                raise ValueError(f"Invalid role ID {raw_id!r}")
            numeric_id = int(stripped)
        if numeric_id <= 0 or numeric_id > MAX_BIGINT:
            raise ValueError(f"Invalid role ID {raw_id!r}")
        if numeric_id not in seen:
            seen.add(numeric_id)
            normalized.append(numeric_id)
    return normalized


def find_overlapping_role_ids(
    *,
    proposed_role_ids: Iterable[int],
    existing_role_ids: Iterable[int],
) -> list[int]:
    """Returns proposed role IDs that also appear in `existing_role_ids`, preserving proposed order."""
    existing_set = set(existing_role_ids)
    return [rid for rid in proposed_role_ids if rid in existing_set]


def require_no_admin_blocked_role_overlap(
    *,
    proposed_role_ids: Iterable[int],
    existing_role_ids: Iterable[int],
    overlap_target: Literal["admin", "blocked"],
) -> None:
    """Raises `ServerConfigError` when `proposed_role_ids` overlaps `existing_role_ids`."""
    overlap = find_overlapping_role_ids(
        proposed_role_ids=proposed_role_ids,
        existing_role_ids=existing_role_ids,
    )
    if overlap:
        raise ServerConfigError.admin_blocked_role_overlap(
            role_ids=overlap,
            overlap_target=overlap_target,
        )


def require_not_blocking_everyone_role(*, role_ids: Iterable[int], guild_id: int) -> None:
    """Raises `ServerConfigError` (`BLOCKED_EVERYONE_ROLE`) when `@everyone` (`guild_id`) is in `role_ids`."""
    if guild_id in role_ids:
        raise ServerConfigError.blocked_everyone_role(role_id=guild_id)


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


def parse_server_config_emoji(*, raw: str | None, field_name: str) -> str | None:
    """Normalizes an optional emoji string, raising `ServerConfigError` on invalid format."""
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        return normalize_emoji(stripped, field_name=field_name)
    except ValueError as err:
        is_shortcode = stripped.startswith(":") and stripped.endswith(":") and len(stripped) > 2
        raise ServerConfigError.emoji_invalid_format(
            raw_value=stripped,
            is_shortcode=is_shortcode,
        ) from err


def resolve_updated_fame_emojis(
    *,
    current_fame_emoji_id: str | None,
    current_defame_emoji_id: str | None,
    field: Literal["fame", "defame"],
    emoji_value: str | None,
) -> tuple[str | None, str | None]:
    """Computes the updated `(fame_emoji_id, defame_emoji_id)` pair and enforces distinctness."""
    new_fame = emoji_value if field == "fame" else current_fame_emoji_id
    new_defame = emoji_value if field == "defame" else current_defame_emoji_id
    try:
        return validate_fame_emoji_ids(fame_emoji_id=new_fame, defame_emoji_id=new_defame)
    except ValueError as err:
        raise ServerConfigError.same_fame_emoji() from err
