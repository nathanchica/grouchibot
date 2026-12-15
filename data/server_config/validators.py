from collections.abc import Iterable
from typing import Annotated

from pydantic import Field, model_validator

from data.common.errors import RoleOverlapError
from data.common.types import UNSET, UnsetType
from data.common.validators import (
    DataInputModel,
    NormalizedEmoji,
    SnowflakeId,
    UniqueSnowflakes,
    UtcDatetime,
    str_enum_validator,
)
from data.server_config.constants import (
    SERVER_CONFIG_MAX_ADMIN_ROLES,
    SERVER_CONFIG_MAX_BLOCKED_ROLES,
    EmbedColor,
)
from utils.emoji import emoji_comparison_key


def ensure_disjoint_roles(
    *,
    admin_role_ids: Iterable[int],
    blocked_role_ids: Iterable[int],
) -> None:
    """Raises `RoleOverlapError` when any role ID appears in both `admin_role_ids` and `blocked_role_ids`."""
    if set(admin_role_ids) & set(blocked_role_ids):
        raise RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap")


EmbedColorField = Annotated[EmbedColor, str_enum_validator(EmbedColor)]
AdminRoleIds = Annotated[UniqueSnowflakes, Field(max_length=SERVER_CONFIG_MAX_ADMIN_ROLES)]
BlockedRoleIds = Annotated[UniqueSnowflakes, Field(max_length=SERVER_CONFIG_MAX_BLOCKED_ROLES)]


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
