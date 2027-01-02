from data.classicrank.validators import ClassicRankGuildName, ClassicRankWorld, ValidatedClassicRankGuild
from data.common.validators import (
    DataInputModel,
    NonNegativeBigInt,
    PlainDate,
    SnowflakeId,
    UnsetOrNullableSnowflakeId,
    UtcDatetime,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.normalization import normalize_classicrank_guild_name_key
from utils.types import UNSET


class GetGuildRosterWatchConfigInput(DataInputModel):
    """Validated input parameters for fetching a server's guild roster watch configuration."""

    server_id: SnowflakeId


class DeleteGuildRosterWatchConfigInput(DataInputModel):
    """Validated input parameters for deleting a server's guild roster watch configuration."""

    server_id: SnowflakeId


class UpdateGuildRosterWatchConfigInput(DataInputModel):
    """Validated input parameters for upserting or updating a guild roster watch configuration."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    channel_id: UnsetOrNullableSnowflakeId = UNSET


class RegisterWatchedGuildInput(DataInputModel):
    """Validated input parameters for registering a watched guild with a baseline snapshot."""

    server_id: SnowflakeId
    guild: ValidatedClassicRankGuild
    curr_time: UtcDatetime


class RemoveWatchedGuildInput(DataInputModel):
    """Validated input parameters for removing a watched guild from a server."""

    server_id: SnowflakeId
    guild_name: ClassicRankGuildName
    curr_time: UtcDatetime
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD

    @property
    def normalized_guild_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `guild_name`."""
        return normalize_classicrank_guild_name_key(name=self.guild_name)


class GetGuildRosterWatchPostServerIdsInput(DataInputModel):
    """Validated input parameters for fetching servers that completed today's roster check."""

    utc_day: PlainDate


class CreateGuildRosterWatchPostInput(DataInputModel):
    """Validated input parameters for recording a per-server daily guild roster watch post."""

    server_id: SnowflakeId
    utc_day: PlainDate
    departed_count: NonNegativeBigInt
    missing_guild_count: NonNegativeBigInt
    posted_at: UtcDatetime
