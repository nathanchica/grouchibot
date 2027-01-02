"""Strict Pydantic input validators for guild applications data-layer queries."""

from typing import Annotated

from pydantic import AfterValidator, BeforeValidator

from data.classicrank.validators import (
    ClassicRankGuildNormalizedName,
    ClassicRankWorld,
)
from data.common.validators import (
    DataInputModel,
    PositiveBigInt,
    SnowflakeId,
    UtcDatetime,
    coerce_non_string_iterable,
    str_enum_validator,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import GuildApplicationStatus


def _coerce_statuses_iterable(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(
        value,
        error_message="statuses must be an iterable of GuildApplicationStatus values, not a single string or mapping",
    )


def _dedupe_statuses_preserve_order(
    items: tuple[GuildApplicationStatus, ...],
) -> tuple[GuildApplicationStatus, ...]:
    return tuple(dict.fromkeys(items))


GuildApplicationStatusField = Annotated[GuildApplicationStatus, str_enum_validator(GuildApplicationStatus)]
UniqueGuildApplicationStatuses = Annotated[
    tuple[GuildApplicationStatusField, ...],
    BeforeValidator(_coerce_statuses_iterable),
    AfterValidator(_dedupe_statuses_preserve_order),
]


class GetServerApplicationConfigInput(DataInputModel):
    """Validated input parameters for fetching a server's guild applications config."""

    server_id: SnowflakeId
    use_cache: bool = True


class GetApplicationGuildConfigInput(DataInputModel):
    """Validated input parameters for fetching a guild application config by surrogate ID."""

    server_id: SnowflakeId
    guild_config_id: PositiveBigInt
    use_cache: bool = True


class GetApplicationGuildConfigByKeyInput(DataInputModel):
    """Validated input parameters for fetching a guild application config by `(world, normalized_guild_name)`."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    use_cache: bool = True


class GetGuildApplicationInput(DataInputModel):
    """Validated input parameters for fetching a guild application by primary key."""

    application_id: PositiveBigInt
    server_id: SnowflakeId | None = None


class GetGuildApplicationByThreadInput(DataInputModel):
    """Validated input parameters for fetching a guild application by Discord thread ID."""

    thread_id: SnowflakeId
    server_id: SnowflakeId | None = None


class GetActiveGuildApplicationInput(DataInputModel):
    """Validated input parameters for fetching a user's active application for one guild."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    applicant_user_id: SnowflakeId
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD


class GetResolvedApplicationsWithOpenThreadsInput(DataInputModel):
    """Validated input parameters for fetching resolved applications that still have open threads."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    applicant_user_id: SnowflakeId
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD


class GetTrackedApplicationThreadInput(DataInputModel):
    """Validated input parameters for looking up a tracked thread entry."""

    thread_id: SnowflakeId
    use_cache: bool = True


class GetIndexedApplicantApplicationIdsInput(DataInputModel):
    """Validated input parameters for looking up an applicant's indexed application IDs."""

    server_id: SnowflakeId
    applicant_user_id: SnowflakeId
    use_cache: bool = True


class GetApplicantApplicationsInput(DataInputModel):
    """Validated input parameters for listing a user's applications in a server."""

    server_id: SnowflakeId
    applicant_user_id: SnowflakeId
    statuses: UniqueGuildApplicationStatuses | None = None


class GetApplicantIndexedApplicationsInput(DataInputModel):
    """Validated input parameters for listing an applicant's active and 7-day-resolved applications."""

    server_id: SnowflakeId
    applicant_user_id: SnowflakeId


class GetAllIndexedApplicationRowsInput(DataInputModel):
    """Validated input parameters for querying lightweight index projection rows."""

    server_id: SnowflakeId | None = None
    require_thread_id: bool = False


class GetGuildApplicationsByStatusInput(DataInputModel):
    """Validated input parameters for listing one guild's applications matching `statuses`."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    statuses: UniqueGuildApplicationStatuses
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD


class GetGuildWaitlistEntriesInput(DataInputModel):
    """Validated input parameters for listing a guild's ordered waitlist entries."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    include_pending: bool = True


class GetGuildApplicationStatusCountsInput(DataInputModel):
    """Validated input parameters for counting active applications for one guild."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD


class GetServerActiveApplicationCountsInput(DataInputModel):
    """Validated input parameters for counting active applications across a server."""

    server_id: SnowflakeId


class GetPendingRemovalCleanupInput(DataInputModel):
    """Validated input parameters for fetching rows awaiting guild-removal fan-out cleanup."""

    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class GetActiveApplicationsForThreadHealthCheckInput(DataInputModel):
    """Validated input parameters for selecting active applications due for thread health checks."""

    null_thread_created_before: UtcDatetime
    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class GetExpiredDraftApplicationsInput(DataInputModel):
    """Validated input parameters for selecting abandoned draft applications."""

    inactive_before: UtcDatetime
    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class GetWaitlistPendingByOfferedTimeInput(DataInputModel):
    """Validated input parameters for selecting `waitlist_pending` rows by `waitlist_offered_at`."""

    offered_before: UtcDatetime
    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class GetApplicationsDueForKeepaliveInput(DataInputModel):
    """Validated input parameters for selecting `open` applications due for a keepalive ping."""

    keepalive_before: UtcDatetime
    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class GetApplicationsDueForThreadDeletionInput(DataInputModel):
    """Validated input parameters for selecting waitlisted or resolved applications with threads due for deletion."""

    delete_before: UtcDatetime
    server_id: SnowflakeId | None = None
    limit: PositiveBigInt | None = None


class HasActiveWaitlistWithRoleInput(DataInputModel):
    """Validated input parameters for checking whether a user holds another confirmed waitlist role row."""

    server_id: SnowflakeId
    applicant_user_id: SnowflakeId
    role_id: SnowflakeId
    exclude_application_id: PositiveBigInt | None = None
