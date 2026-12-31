from enum import StrEnum
from typing import Final

GLOBAL_METRIC_SERVER_ID: Final[int] = 0
METRIC_KEY_MAX_LENGTH: Final[int] = 128
METRIC_KEY_PATTERN: Final[str] = r"^[a-z0-9_.:-]+$"

CMD_SLASH_PREFIX: Final[str] = "cmd.slash."
CMD_MENTION_PREFIX: Final[str] = "cmd.mention."
CMD_AUTOCOMPLETE_PREFIX: Final[str] = "cmd.autocomplete."
LATENCY_SLASH_PREFIX: Final[str] = "latency.cmd_slash"
LATENCY_MENTION_PREFIX: Final[str] = "latency.cmd_mention"

LATENCY_BUCKETS: Final[tuple[tuple[float | None, str], ...]] = (
    (100.0, "lt_100ms"),
    (250.0, "100_250ms"),
    (500.0, "250_500ms"),
    (1000.0, "500_1000ms"),
    (None, "ge_1000ms"),
)
LATENCY_BUCKET_ORDER: Final[tuple[str, ...]] = tuple(label for _, label in LATENCY_BUCKETS)


class MetricOutcome(StrEnum):
    """Canonical command and autocomplete execution outcomes."""

    OK = "ok"
    REJECTED = "rejected"
    RESTRICTED = "restricted"
    DB_ERROR = "db_error"
    ERROR = "error"
    NOT_FOUND = "not_found"


class MetricName(StrEnum):
    """Canonical static metric keys recorded across Grouchibot."""

    # UI interactions
    UI_COMPONENT_INVOKED = "ui.component.invoked"
    UI_MODAL_SUBMITTED = "ui.modal.submitted"
    UI_INTERACTION_RESTRICTED = "ui.interaction.restricted"
    UI_INTERACTION_CALLER_DENIED = "ui.interaction.caller_denied"

    # Reactions
    REACTION_FAME_JOIN_APPLIED = "reaction.fame_join.applied"
    REACTION_FAME_GENERAL_RAISE = "reaction.fame_general.raise"
    REACTION_FAME_GENERAL_DROP = "reaction.fame_general.drop"
    REACTION_FAST_PATH_DROPPED = "reaction.fast_path.dropped"
    REACTION_FAST_PATH_PASSED = "reaction.fast_path.passed"

    # Debouncer
    DEBOUNCER_FAME_EDIT_SCHEDULED = "debouncer.fame_edit.scheduled"
    DEBOUNCER_FAME_EDIT_COALESCED = "debouncer.fame_edit.coalesced"
    DEBOUNCER_FAME_EDIT_SENT_OK = "debouncer.fame_edit.sent_ok"
    DEBOUNCER_FAME_EDIT_SENT_ERROR = "debouncer.fame_edit.sent_error"

    # Caches
    CACHE_SERVER_CONFIG_HIT = "cache.server_config.hit"
    CACHE_SERVER_CONFIG_MISS = "cache.server_config.miss"
    CACHE_USER_SETTINGS_HIT = "cache.user_settings.hit"
    CACHE_USER_SETTINGS_MISS = "cache.user_settings.miss"
    CACHE_USER_AVAILABILITY_HIT = "cache.user_availability.hit"
    CACHE_USER_AVAILABILITY_MISS = "cache.user_availability.miss"
    CACHE_USER_CHARACTERS_HIT = "cache.user_characters.hit"
    CACHE_USER_CHARACTERS_MISS = "cache.user_characters.miss"
    CACHE_USER_TIMEOUT_HIT = "cache.user_timeout.hit"
    CACHE_USER_TIMEOUT_MISS = "cache.user_timeout.miss"
    CACHE_CLASSICRANK_HIT = "cache.classicrank.hit"
    CACHE_CLASSICRANK_MISS = "cache.classicrank.miss"
    CACHE_AVATAR_HIT = "cache.avatar.hit"
    CACHE_AVATAR_MISS = "cache.avatar.miss"
    CACHE_ROTATION_CHANNEL_HIT = "cache.rotation_channel.hit"
    CACHE_ROTATION_CHANNEL_MISS = "cache.rotation_channel.miss"
    CACHE_GUILD_APPLICATIONS_CONFIG_HIT = "cache.guild_applications_config.hit"
    CACHE_GUILD_APPLICATIONS_CONFIG_MISS = "cache.guild_applications_config.miss"

    # Reliability & safety
    DB_RETRY_OPERATIONS = "db.retry.operations"
    DB_RETRY_ATTEMPTED = "db.retry.attempted"
    DB_RETRY_RECOVERED = "db.retry.recovered"
    DB_RETRY_EXHAUSTED = "db.retry.exhausted"
    SAFETY_MENTION_IDEMPOTENCY_DEDUPLICATED = "safety.mention_idempotency.deduplicated"
    SAFETY_FAME_REACTION_DUPLICATE_BLOCKED = "safety.fame_reaction.duplicate_blocked"

    # Domain lifecycle
    PARTY_CREATED = "party.created"
    PARTY_DELETED = "party.deleted"
    PARTY_MEMBER_JOINED = "party.member_joined"
    PARTY_MEMBER_JOINED_TEMPORARY = "party.member_joined.temporary"
    PARTY_MEMBER_JOINED_PERMANENT = "party.member_joined.permanent"
    PARTY_MEMBER_LEFT = "party.member_left"
    PARTY_MEMBER_ADDED = "party.member_added"
    PARTY_MEMBER_REMOVED = "party.member_removed"
    PARTY_MEMBER_MOVED = "party.member_moved"
    PARTY_TEMP_EXPIRED_SWEPT = "party.temp_expired_swept"
    TIMEOUT_CREATED = "timeout.created"
    TIMEOUT_CANCELLED = "timeout.cancelled"
    USER_SETTINGS_TIMEZONE_UPDATED = "user_settings.timezone.updated"
    USER_SETTINGS_TIMEZONE_CLEARED = "user_settings.timezone.cleared"
    USER_AVAILABILITY_WEEKLY_UPDATED = "user_availability.weekly.updated"
    USER_AVAILABILITY_SPECIAL_UPDATED = "user_availability.special.updated"
    USER_AVAILABILITY_CLEARED = "user_availability.cleared"
    USER_AVAILABILITY_PAUSED = "user_availability.paused"
    USER_AVAILABILITY_UNPAUSED = "user_availability.unpaused"
    USER_AVAILABILITY_OVERRIDES_EXPIRED_SWEPT = "user_availability.overrides_expired_swept"
    USER_CHARACTER_ADDED = "user_character.added"
    USER_CHARACTER_REMOVED = "user_character.removed"
    ROTATION_CREATED = "rotation.created"
    ROTATION_DELETED = "rotation.deleted"
    ROTATION_STARTED = "rotation.started"
    ROTATION_STOPPED = "rotation.stopped"
    ROTATION_AUTO_STOPPED = "rotation.auto_stopped"
    ROTATION_MEMBER_JOINED = "rotation.member_joined"
    ROTATION_MEMBER_LEFT = "rotation.member_left"
    ROTATION_MEMBER_ADDED = "rotation.member_added"
    ROTATION_MEMBER_REMOVED = "rotation.member_removed"
    ROTATION_SHIFT_CLAIMED = "rotation.shift_claimed"
    ROTATION_SHIFT_CONFIRMED = "rotation.shift_confirmed"
    ROTATION_SHIFT_DECLINED = "rotation.shift_declined"
    ROTATION_SHIFT_COVER_REQUESTED = "rotation.shift_cover_requested"
    ROTATION_SHIFT_AUTO_VACATED = "rotation.shift_auto_vacated"
    ROTATION_FILL_ESCALATED = "rotation.fill_escalated"
    ROTATION_STICKY_REPOSTED = "rotation.sticky_reposted"

    # ClassicRank
    CLASSICRANK_LOOKUP_CACHE_HIT = "classicrank.lookup.cache_hit"
    CLASSICRANK_LOOKUP_API_FETCH = "classicrank.lookup.api_fetch"
    CLASSICRANK_LOOKUP_NEGATIVE_HIT = "classicrank.lookup.negative_hit"
    CLASSICRANK_LOOKUP_STALE_FALLBACK = "classicrank.lookup.stale_fallback"
    CLASSICRANK_LOOKUP_NOT_FOUND = "classicrank.lookup.not_found"
    CLASSICRANK_LOOKUP_ERROR = "classicrank.lookup.error"


# Pure in-memory telemetry keys that can fire while PostgreSQL is suspended; passive-only counters ride along on the
# next active flush, daily UTC snapshot, or shutdown drain rather than waking Neon every 60 seconds.
PASSIVE_METRIC_KEYS: Final[frozenset[str]] = frozenset(
    {
        MetricName.REACTION_FAST_PATH_DROPPED,
        MetricName.CACHE_SERVER_CONFIG_HIT,
        MetricName.CACHE_USER_SETTINGS_HIT,
        MetricName.CACHE_USER_AVAILABILITY_HIT,
        MetricName.CACHE_USER_CHARACTERS_HIT,
        MetricName.CACHE_USER_TIMEOUT_HIT,
        MetricName.CACHE_CLASSICRANK_HIT,
        MetricName.CACHE_AVATAR_HIT,
        MetricName.CACHE_ROTATION_CHANNEL_HIT,
        MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_HIT,
        MetricName.SAFETY_MENTION_IDEMPOTENCY_DEDUPLICATED,
        MetricName.CLASSICRANK_LOOKUP_CACHE_HIT,
        MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT,
    }
)


def slash_command_metric_key(*, command: str, outcome: MetricOutcome) -> str:
    """Builds a normalized slash command counter metric key."""
    return f"{CMD_SLASH_PREFIX}{command}.{outcome.value}"


def mention_command_metric_key(*, command: str, outcome: MetricOutcome) -> str:
    """Builds a normalized mention command counter metric key."""
    return f"{CMD_MENTION_PREFIX}{command}.{outcome.value}"


def autocomplete_metric_key(*, command: str, outcome: MetricOutcome) -> str:
    """Builds a normalized autocomplete counter metric key."""
    return f"{CMD_AUTOCOMPLETE_PREFIX}{command}.{outcome.value}"


class MetricUserType(StrEnum):
    """Actor/event classification stored on counter rollups."""

    ADMIN = "admin"
    REGULAR = "regular"
    SYSTEM = "system"
    UNKNOWN = "unknown"


class MetricActorType(StrEnum):
    """Actor classification stored on daily unique actor rows."""

    ADMIN = "admin"
    REGULAR = "regular"
    UNKNOWN = "unknown"


_ACTOR_TYPE_PRIORITY: Final[dict[MetricActorType, int]] = {
    MetricActorType.UNKNOWN: 0,
    MetricActorType.REGULAR: 1,
    MetricActorType.ADMIN: 2,
}


def merge_actor_types(*, existing: MetricActorType, incoming: MetricActorType) -> MetricActorType:
    """Merges two `MetricActorType` values with precedence `ADMIN > REGULAR > UNKNOWN`."""
    if _ACTOR_TYPE_PRIORITY[incoming] >= _ACTOR_TYPE_PRIORITY[existing]:
        return incoming
    return existing
