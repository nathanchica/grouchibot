import re
from collections.abc import Iterable
from typing import Annotated

import emoji
from pydantic import BeforeValidator, Field, model_validator

from data.common.errors import RoleOverlapError
from data.common.types import UNSET, UnsetType
from data.common.validators import (
    MAX_BIGINT,
    DataInputModel,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    str_enum_validator,
)
from data.config.constants import (
    SERVER_CONFIG_MAX_ADMIN_ROLES,
    SERVER_CONFIG_MAX_BLOCKED_ROLES,
    EmbedColor,
)

_CUSTOM_EMOJI_TAG_RE = re.compile(r"^<a?:[A-Za-z0-9_]+:(?P<id>[0-9]+)>$")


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


def _normalize_custom_emoji_int(parsed: int) -> str:
    if parsed <= 0 or parsed > MAX_BIGINT:
        raise ValueError(f"emoji ID must be between 1 and {MAX_BIGINT}")
    return str(parsed)


def _coerce_emoji(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError("emoji must be a valid emoji string or custom emoji ID")

    if isinstance(value, int):
        return _normalize_custom_emoji_int(value)

    normalized = value.strip()
    if not normalized:
        raise ValueError("emoji must be a non-empty emoji or custom emoji ID")

    if normalized.isascii() and normalized.isdigit():
        return _normalize_custom_emoji_int(int(normalized))

    tag_match = _CUSTOM_EMOJI_TAG_RE.match(normalized)
    if tag_match is not None:
        return _normalize_custom_emoji_int(int(tag_match.group("id")))

    if is_single_unicode_emoji(normalized):
        return normalized

    raise ValueError("emoji must be a standard Unicode emoji, custom emoji ID, or <:name:id> tag")


EmbedColorField = Annotated[EmbedColor, str_enum_validator(EmbedColor)]
AdminRoleIds = Annotated[UniqueSnowflakes, Field(max_length=SERVER_CONFIG_MAX_ADMIN_ROLES)]
BlockedRoleIds = Annotated[UniqueSnowflakes, Field(max_length=SERVER_CONFIG_MAX_BLOCKED_ROLES)]
NormalizedEmoji = Annotated[str, BeforeValidator(_coerce_emoji)]


class GetServerConfigInput(DataInputModel):
    """Validated input parameters for fetching a server configuration."""

    server_id: SnowflakeId
    use_cache: bool = True


class DeleteServerConfigInput(DataInputModel):
    """Validated input parameters for deleting a server configuration."""

    server_id: SnowflakeId


class UpdateServerConfigInput(DataInputModel):
    """Validated input parameters for upserting or partially updating a server configuration."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    embed_color: EmbedColorField | UnsetType = UNSET
    admin_role_ids: AdminRoleIds | UnsetType = UNSET
    blocked_role_ids: BlockedRoleIds | UnsetType = UNSET
    party_divider_role_id: SnowflakeId | UnsetType | None = UNSET
    fame_emoji_id: NormalizedEmoji | UnsetType | None = UNSET
    defame_emoji_id: NormalizedEmoji | UnsetType | None = UNSET

    @model_validator(mode="after")
    def _validate_distinct_fame_emojis(self) -> "UpdateServerConfigInput":
        if (
            not isinstance(self.fame_emoji_id, UnsetType)
            and not isinstance(self.defame_emoji_id, UnsetType)
            and self.fame_emoji_id is not None
            and self.defame_emoji_id is not None
            and emoji_comparison_key(self.fame_emoji_id) == emoji_comparison_key(self.defame_emoji_id)
        ):
            raise ValueError("fame_emoji_id and defame_emoji_id must be different")
        return self
