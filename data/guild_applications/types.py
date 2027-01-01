"""Frozen value types returned by guild applications data-layer queries and mutations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from data.classicrank.constants import (
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from data.classicrank.validators import normalize_classicrank_guild_name_key
from data.common.validators import ensure_utc_datetime
from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationStatus,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from utils.validation import is_datetime, is_enum_member, require_non_negative_int, require_positive_int

_WORLD_REGEX = re.compile(CLASSICRANK_WORLD_PATTERN)
_USER_RESOLVED_STATUSES: tuple[GuildApplicationStatus, ...] = (
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
    GuildApplicationStatus.USER_CANCELLED,
)
_MANUAL_WAITLIST_PREVIOUS_STATUSES: tuple[GuildApplicationStatus, ...] = (
    GuildApplicationStatus.DRAFT,
    GuildApplicationStatus.OPEN,
)


def _require_instance[T](*, value: object, expected_type: type[T], name: str) -> T:
    if not isinstance(value, expected_type):
        raise ValueError(f"{name} must be a {expected_type.__name__} instance")
    return value


def _require_mapping(*, value: object, name: str) -> Mapping[object, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    return value


def _require_nonempty_str(*, value: object, name: str, max_length: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if max_length is not None and len(value) > max_length:
        raise ValueError(f"{name} must be at most {max_length} characters")
    return value


def _require_optional_nonempty_str(*, value: object, name: str, max_length: int | None = None) -> str | None:
    if value is None:
        return None
    return _require_nonempty_str(value=value, name=name, max_length=max_length)


def _require_world_key(*, value: object, name: str = "world") -> str:
    text = _require_nonempty_str(value=value, name=name, max_length=CLASSICRANK_WORLD_MAX_LENGTH)
    if text != text.strip() or text != text.lower() or _WORLD_REGEX.fullmatch(text) is None:
        raise ValueError(
            f"{name} must be a trimmed lowercase identifier matching {CLASSICRANK_WORLD_PATTERN} "
            f"and at most {CLASSICRANK_WORLD_MAX_LENGTH} characters"
        )
    return text


def _require_normalized_guild_name(*, value: object, name: str = "normalized_guild_name") -> str:
    text = _require_nonempty_str(
        value=value,
        name=name,
        max_length=CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    )
    if text != text.strip() or text != normalize_classicrank_guild_name_key(name=text):
        raise ValueError(f"{name} must be a trimmed casefolded NFC guild key")
    return text


def _require_optional_positive_int(*, value: int | None, name: str) -> int | None:
    if value is None:
        return None
    return require_positive_int(value=value, name=name)


def _require_card_pointer_pair(*, card_channel_id: int | None, card_message_id: int | None) -> None:
    # Match the DB CHECK constraint `(card_channel_id IS NULL) = (card_message_id IS NULL)`.
    if (card_channel_id is None) != (card_message_id is None):
        raise ValueError("card_channel_id and card_message_id must both be set or both be None")


def _require_utc_datetime(*, value: datetime, name: str) -> datetime:
    if not is_datetime(value):
        raise ValueError(f"{name} must be a datetime")
    return ensure_utc_datetime(value)


def _require_optional_utc_datetime(*, value: datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    return _require_utc_datetime(value=value, name=name)


def _require_waitlist_position_range(*, value: int, name: str = "waitlist_position") -> int:
    validated = require_positive_int(value=value, name=name)
    if validated > GUILD_APPLICATIONS_MAX_WAITLIST_SIZE:
        raise ValueError(f"{name} must be between 1 and {GUILD_APPLICATIONS_MAX_WAITLIST_SIZE}")
    return validated


def _require_bool(*, value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _format_status_value(status: object) -> str:
    # Guard against transient ORM rows whose status is None or a non-enum value.
    return repr(status.value) if is_enum_member(status, GuildApplicationStatus) else repr(status)


def _require_transitioned_guild_removed_apps(
    *,
    applications: object,
    server_id: int,
) -> None:
    if not isinstance(applications, tuple):
        raise ValueError("transitioned_applications must be a tuple of GuildApplication instances")
    for app in applications:
        _require_instance(value=app, expected_type=GuildApplication, name="transitioned_applications entries")
        if app.server_id != server_id:
            raise ValueError(
                f"Transitioned application '{app.id}' belongs to server '{app.server_id}', expected '{server_id}'"
            )
        if app.status != GuildApplicationStatus.GUILD_REMOVED:
            raise ValueError(
                f"Transitioned application '{app.id}' must have status 'guild_removed', "
                f"got {_format_status_value(app.status)}"
            )


def _require_shift_tuple(*, value: object, name: str) -> tuple[WaitlistPositionShift, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple of WaitlistPositionShift instances")
    for shift in value:
        _require_instance(value=shift, expected_type=WaitlistPositionShift, name=f"{name} entries")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class GuildApplicationKey:
    """Composite world and normalized guild name key scoped under a Discord server."""

    world: str
    normalized_guild_name: str

    def __post_init__(self) -> None:
        _require_world_key(value=self.world)
        _require_normalized_guild_name(value=self.normalized_guild_name)


@dataclass(frozen=True, slots=True, kw_only=True)
class GuildApplicationStatusCounts:
    """Counts of active guild applications broken down by lifecycle status."""

    draft: int = 0
    open: int = 0
    waitlist_pending: int = 0
    waitlisted: int = 0

    def __post_init__(self) -> None:
        require_non_negative_int(value=self.draft, name="draft")
        require_non_negative_int(value=self.open, name="open")
        require_non_negative_int(value=self.waitlist_pending, name="waitlist_pending")
        require_non_negative_int(value=self.waitlisted, name="waitlisted")

    @property
    def active_total(self) -> int:
        """Total number of active applications including drafts."""
        return self.draft + self.open + self.waitlist_pending + self.waitlisted

    @property
    def submitted_active_total(self) -> int:
        """Total number of submitted active applications (excluding drafts)."""
        return self.open + self.waitlist_pending + self.waitlisted

    @property
    def waitlist_total(self) -> int:
        """Total waitlist occupancy across pending confirmation and confirmed waitlisted rows."""
        return self.waitlist_pending + self.waitlisted


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerActiveApplicationCounts:
    """Per-guild and server-wide active guild application counts for one Discord server."""

    server_id: int
    by_guild: Mapping[GuildApplicationKey, GuildApplicationStatusCounts]
    totals: GuildApplicationStatusCounts

    def __post_init__(self) -> None:
        require_positive_int(value=self.server_id, name="server_id")
        raw_by_guild = _require_mapping(value=self.by_guild, name="by_guild")
        _require_instance(value=self.totals, expected_type=GuildApplicationStatusCounts, name="totals")

        copied: dict[GuildApplicationKey, GuildApplicationStatusCounts] = {}
        draft_sum = 0
        open_sum = 0
        waitlist_pending_sum = 0
        waitlisted_sum = 0
        for raw_key, raw_counts in raw_by_guild.items():
            key = _require_instance(value=raw_key, expected_type=GuildApplicationKey, name="by_guild keys")
            counts = _require_instance(
                value=raw_counts,
                expected_type=GuildApplicationStatusCounts,
                name="by_guild values",
            )
            copied[key] = counts
            draft_sum += counts.draft
            open_sum += counts.open
            waitlist_pending_sum += counts.waitlist_pending
            waitlisted_sum += counts.waitlisted

        expected_totals = GuildApplicationStatusCounts(
            draft=draft_sum,
            open=open_sum,
            waitlist_pending=waitlist_pending_sum,
            waitlisted=waitlisted_sum,
        )
        if self.totals != expected_totals:
            raise ValueError("totals must match the exact sum of counts across by_guild")

        # Freeze the mapping so callers cannot mutate the container after construction.
        object.__setattr__(self, "by_guild", MappingProxyType(copied))

    def for_guild(self, *, world: str, normalized_guild_name: str) -> GuildApplicationStatusCounts:
        """Returns active counts for `(world, normalized_guild_name)`, defaulting to all zeros."""
        key = GuildApplicationKey(world=world, normalized_guild_name=normalized_guild_name)
        return self.by_guild.get(key, GuildApplicationStatusCounts())


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistEntry:
    """Lightweight waitlist projection used for the Waitlist Index Board and reorder operations."""

    application_id: int
    server_id: int
    world: str
    normalized_guild_name: str
    guild_name_snapshot: str
    applicant_user_id: int
    applicant_username_snapshot: str | None = None
    applicant_display_name_snapshot: str | None = None
    character_name: str | None = None
    preferred_name_snapshot: str | None = None
    status: GuildApplicationStatus
    waitlist_position: int
    card_channel_id: int | None = None
    card_message_id: int | None = None
    thread_id: int | None = None
    thread_status_message_id: int | None = None
    waitlist_prompt_message_id: int | None = None
    waitlist_offered_at: datetime

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.server_id, name="server_id")
        _require_world_key(value=self.world)
        _require_normalized_guild_name(value=self.normalized_guild_name)
        _require_nonempty_str(
            value=self.guild_name_snapshot,
            name="guild_name_snapshot",
            max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH,
        )
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")
        _require_optional_nonempty_str(
            value=self.applicant_username_snapshot,
            name="applicant_username_snapshot",
            max_length=GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
        )
        _require_optional_nonempty_str(
            value=self.applicant_display_name_snapshot,
            name="applicant_display_name_snapshot",
            max_length=GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
        )
        _require_optional_nonempty_str(value=self.character_name, name="character_name")
        _require_optional_nonempty_str(
            value=self.preferred_name_snapshot,
            name="preferred_name_snapshot",
            max_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
        )
        if not is_enum_member(self.status, GuildApplicationStatus):
            raise ValueError("status must be a GuildApplicationStatus member")
        if self.status not in WAITLIST_GUILD_APPLICATION_STATUSES:
            raise ValueError(f"WaitlistEntry status must be a waitlist status, got {self.status.value!r}")
        _require_waitlist_position_range(value=self.waitlist_position)
        _require_optional_positive_int(value=self.card_channel_id, name="card_channel_id")
        _require_optional_positive_int(value=self.card_message_id, name="card_message_id")
        _require_card_pointer_pair(card_channel_id=self.card_channel_id, card_message_id=self.card_message_id)
        _require_optional_positive_int(value=self.thread_id, name="thread_id")
        _require_optional_positive_int(value=self.thread_status_message_id, name="thread_status_message_id")
        _require_optional_positive_int(value=self.waitlist_prompt_message_id, name="waitlist_prompt_message_id")
        normalized_offered_at = _require_utc_datetime(value=self.waitlist_offered_at, name="waitlist_offered_at")
        object.__setattr__(self, "waitlist_offered_at", normalized_offered_at)


@dataclass(frozen=True, slots=True, kw_only=True)
class MaintenanceApplicationTarget:
    """Lightweight projection (no JSONB payloads) for daily maintenance and thread-health sweeps."""

    application_id: int
    server_id: int
    guild_config_id: int | None = None
    world: str
    normalized_guild_name: str
    guild_name_snapshot: str
    applicant_user_id: int
    status: GuildApplicationStatus
    thread_id: int | None = None
    prereqs_launcher_message_id: int | None = None
    questions_message_id: int | None = None
    edit_prompt_message_id: int | None = None
    thread_status_message_id: int | None = None
    waitlist_prompt_message_id: int | None = None
    card_channel_id: int | None = None
    card_message_id: int | None = None
    card_revision: int = 0
    waitlist_position: int | None = None
    waitlist_offered_at: datetime | None = None
    waitlist_reminder_sent_at: datetime | None = None
    last_keepalive_at: datetime | None = None
    last_activity_at: datetime
    thread_delete_after: datetime | None = None
    removal_waitlist_role_id: int | None = None
    created_at: datetime

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.server_id, name="server_id")
        _require_optional_positive_int(value=self.guild_config_id, name="guild_config_id")
        _require_world_key(value=self.world)
        _require_normalized_guild_name(value=self.normalized_guild_name)
        _require_nonempty_str(
            value=self.guild_name_snapshot,
            name="guild_name_snapshot",
            max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH,
        )
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")
        if not is_enum_member(self.status, GuildApplicationStatus):
            raise ValueError("status must be a GuildApplicationStatus member")
        # Match active_requires_guild_config so active rows never lose their guild config link.
        if self.status in ACTIVE_GUILD_APPLICATION_STATUSES and self.guild_config_id is None:
            raise ValueError(f"guild_config_id is required when status is {self.status.value!r}")
        _require_optional_positive_int(value=self.thread_id, name="thread_id")
        _require_optional_positive_int(value=self.prereqs_launcher_message_id, name="prereqs_launcher_message_id")
        _require_optional_positive_int(value=self.questions_message_id, name="questions_message_id")
        _require_optional_positive_int(value=self.edit_prompt_message_id, name="edit_prompt_message_id")
        _require_optional_positive_int(value=self.thread_status_message_id, name="thread_status_message_id")
        _require_optional_positive_int(value=self.waitlist_prompt_message_id, name="waitlist_prompt_message_id")
        _require_optional_positive_int(value=self.card_channel_id, name="card_channel_id")
        _require_optional_positive_int(value=self.card_message_id, name="card_message_id")
        _require_card_pointer_pair(card_channel_id=self.card_channel_id, card_message_id=self.card_message_id)
        require_non_negative_int(value=self.card_revision, name="card_revision")

        # Match waitlist_position_status requiring position (1..100) iff in a waitlist status.
        if self.status in WAITLIST_GUILD_APPLICATION_STATUSES:
            if self.waitlist_position is None:
                raise ValueError(f"waitlist_position is required when status is {self.status.value!r}")
            _require_waitlist_position_range(value=self.waitlist_position)
        elif self.waitlist_position is not None:
            raise ValueError(f"waitlist_position must be None when status is {self.status.value!r}")

        # Match waitlist_pending_offered_at and waitlist_reminder_requires_offer CHECK constraints.
        normalized_offered_at = _require_optional_utc_datetime(
            value=self.waitlist_offered_at,
            name="waitlist_offered_at",
        )
        if self.status in WAITLIST_GUILD_APPLICATION_STATUSES and normalized_offered_at is None:
            raise ValueError(f"waitlist_offered_at is required when status is {self.status.value!r}")

        normalized_reminder_at = _require_optional_utc_datetime(
            value=self.waitlist_reminder_sent_at,
            name="waitlist_reminder_sent_at",
        )
        if normalized_reminder_at is not None and normalized_offered_at is None:
            raise ValueError("waitlist_reminder_sent_at requires waitlist_offered_at to be set")

        # Match thread_delete_after_status from migration 0020 (accepted/rejected, or waitlisted with a thread).
        normalized_delete_after = _require_optional_utc_datetime(
            value=self.thread_delete_after,
            name="thread_delete_after",
        )
        if normalized_delete_after is not None and not (
            self.status in RESOLVED_DECISION_GUILD_APPLICATION_STATUSES
            or (self.status == GuildApplicationStatus.WAITLISTED and self.thread_id is not None)
        ):
            if self.status == GuildApplicationStatus.WAITLISTED:
                raise ValueError("thread_delete_after requires thread_id when status is 'waitlisted'")
            raise ValueError(f"thread_delete_after must be None when status is {self.status.value!r}")

        # Match removal_waitlist_role_valid (positive and guild_removed only).
        if self.removal_waitlist_role_id is not None:
            require_positive_int(value=self.removal_waitlist_role_id, name="removal_waitlist_role_id")
            if self.status != GuildApplicationStatus.GUILD_REMOVED:
                raise ValueError(f"removal_waitlist_role_id must be None when status is {self.status.value!r}")

        object.__setattr__(self, "waitlist_offered_at", normalized_offered_at)
        object.__setattr__(self, "waitlist_reminder_sent_at", normalized_reminder_at)
        object.__setattr__(
            self,
            "last_keepalive_at",
            _require_optional_utc_datetime(value=self.last_keepalive_at, name="last_keepalive_at"),
        )
        object.__setattr__(
            self,
            "last_activity_at",
            _require_utc_datetime(value=self.last_activity_at, name="last_activity_at"),
        )
        object.__setattr__(self, "thread_delete_after", normalized_delete_after)
        object.__setattr__(
            self,
            "created_at",
            _require_utc_datetime(value=self.created_at, name="created_at"),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisterApplicationGuildResult:
    """Result of registering a new guild under a server's application configuration."""

    config: ServerApplicationConfig
    guild: ServerApplicationGuild

    def __post_init__(self) -> None:
        _require_instance(value=self.config, expected_type=ServerApplicationConfig, name="config")
        _require_instance(value=self.guild, expected_type=ServerApplicationGuild, name="guild")
        if self.guild.server_id != self.config.server_id:
            raise ValueError(
                f"Registered guild belongs to server '{self.guild.server_id}', expected '{self.config.server_id}'"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoveApplicationGuildResult:
    """Result of atomically removing one guild and transitioning its active applications."""

    removed_guild: ServerApplicationGuild
    updated_config: ServerApplicationConfig
    transitioned_applications: tuple[GuildApplication, ...]

    def __post_init__(self) -> None:
        _require_instance(value=self.removed_guild, expected_type=ServerApplicationGuild, name="removed_guild")
        _require_instance(value=self.updated_config, expected_type=ServerApplicationConfig, name="updated_config")
        if self.removed_guild.server_id != self.updated_config.server_id:
            raise ValueError(
                f"Removed guild belongs to server '{self.removed_guild.server_id}', "
                f"expected '{self.updated_config.server_id}'"
            )
        _require_transitioned_guild_removed_apps(
            applications=self.transitioned_applications,
            server_id=self.updated_config.server_id,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ResetServerApplicationConfigResult:
    """Result of atomically resetting a server's application config and transitioning active apps."""

    removed_config: ServerApplicationConfig
    transitioned_applications: tuple[GuildApplication, ...]

    def __post_init__(self) -> None:
        _require_instance(value=self.removed_config, expected_type=ServerApplicationConfig, name="removed_config")
        _require_transitioned_guild_removed_apps(
            applications=self.transitioned_applications,
            server_id=self.removed_config.server_id,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistPositionRow:
    """Lightweight locked waitlist row projection (omits JSONB payloads) for reorder and compaction."""

    application_id: int
    status: GuildApplicationStatus
    waitlist_position: int
    thread_id: int | None = None
    thread_status_message_id: int | None = None
    waitlist_prompt_message_id: int | None = None

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        if not is_enum_member(self.status, GuildApplicationStatus):
            raise ValueError("status must be a GuildApplicationStatus member")
        if self.status not in WAITLIST_GUILD_APPLICATION_STATUSES:
            raise ValueError(f"WaitlistPositionRow status must be a waitlist status, got {self.status.value!r}")
        _require_waitlist_position_range(value=self.waitlist_position)
        _require_optional_positive_int(value=self.thread_id, name="thread_id")
        _require_optional_positive_int(value=self.thread_status_message_id, name="thread_status_message_id")
        _require_optional_positive_int(value=self.waitlist_prompt_message_id, name="waitlist_prompt_message_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistPositionShift:
    """Describes a waitlisted application whose position changed during reorder or compaction."""

    application_id: int
    status: GuildApplicationStatus
    old_position: int
    new_position: int
    thread_id: int | None = None
    thread_status_message_id: int | None = None
    waitlist_prompt_message_id: int | None = None

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        if not is_enum_member(self.status, GuildApplicationStatus):
            raise ValueError("status must be a GuildApplicationStatus member")
        if self.status not in WAITLIST_GUILD_APPLICATION_STATUSES:
            raise ValueError(f"WaitlistPositionShift status must be a waitlist status, got {self.status.value!r}")
        _require_waitlist_position_range(value=self.old_position, name="old_position")
        _require_waitlist_position_range(value=self.new_position, name="new_position")
        if self.old_position == self.new_position:
            raise ValueError("old_position and new_position must differ")
        _require_optional_positive_int(value=self.thread_id, name="thread_id")
        _require_optional_positive_int(value=self.thread_status_message_id, name="thread_status_message_id")
        _require_optional_positive_int(value=self.waitlist_prompt_message_id, name="waitlist_prompt_message_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferWaitlistResult:
    """Result of moving an open application into `waitlist_pending` at the end of the waitlist."""

    application: GuildApplication
    waitlist_total: int

    def __post_init__(self) -> None:
        _require_instance(value=self.application, expected_type=GuildApplication, name="application")
        if self.application.status != GuildApplicationStatus.WAITLIST_PENDING:
            raise ValueError(
                f"OfferWaitlistResult application must have status 'waitlist_pending', "
                f"got {_format_status_value(self.application.status)}"
            )
        _require_waitlist_position_range(value=self.waitlist_total, name="waitlist_total")
        if self.application.waitlist_position != self.waitlist_total:
            raise ValueError(
                f"OfferWaitlistResult application waitlist_position ({self.application.waitlist_position}) "
                f"must equal waitlist_total ({self.waitlist_total})"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class ManualWaitlistResult:
    """Result of manually adding or transitioning an application directly into `waitlisted` status."""

    application: GuildApplication
    waitlist_total: int
    previous_status: GuildApplicationStatus | None = None

    def __post_init__(self) -> None:
        _require_instance(value=self.application, expected_type=GuildApplication, name="application")
        if self.application.status != GuildApplicationStatus.WAITLISTED:
            raise ValueError(
                f"ManualWaitlistResult application must have status 'waitlisted', "
                f"got {_format_status_value(self.application.status)}"
            )
        if self.application.is_manual_waitlist is not True:
            raise ValueError("ManualWaitlistResult application must have is_manual_waitlist=True")
        _require_waitlist_position_range(value=self.waitlist_total, name="waitlist_total")
        if self.application.waitlist_position != self.waitlist_total:
            raise ValueError(
                f"ManualWaitlistResult application waitlist_position ({self.application.waitlist_position}) "
                f"must equal waitlist_total ({self.waitlist_total})"
            )
        if self.previous_status is not None:
            if not is_enum_member(self.previous_status, GuildApplicationStatus):
                raise ValueError("previous_status must be a GuildApplicationStatus member or None")
            if self.previous_status not in _MANUAL_WAITLIST_PREVIOUS_STATUSES:
                raise ValueError(
                    f"ManualWaitlistResult previous_status must be None, draft, or open, "
                    f"got {self.previous_status.value!r}"
                )


@dataclass(frozen=True, slots=True, kw_only=True)
class ReorderWaitlistResult:
    """Result of moving a waitlisted application to a target 1-based position."""

    application: GuildApplication
    old_position: int
    new_position: int
    total: int
    shifted_entries: tuple[WaitlistPositionShift, ...]

    def __post_init__(self) -> None:
        _require_instance(value=self.application, expected_type=GuildApplication, name="application")
        if self.application.status not in WAITLIST_GUILD_APPLICATION_STATUSES:
            raise ValueError(
                f"ReorderWaitlistResult application status must be a waitlist status, "
                f"got {_format_status_value(self.application.status)}"
            )
        _require_waitlist_position_range(value=self.total, name="total")
        _require_waitlist_position_range(value=self.old_position, name="old_position")
        _require_waitlist_position_range(value=self.new_position, name="new_position")
        if self.old_position > self.total:
            raise ValueError(f"old_position ({self.old_position}) cannot exceed total ({self.total})")
        if self.new_position > self.total:
            raise ValueError(f"new_position ({self.new_position}) cannot exceed total ({self.total})")
        if self.application.waitlist_position != self.new_position:
            raise ValueError(
                f"ReorderWaitlistResult application waitlist_position ({self.application.waitlist_position}) "
                f"must equal new_position ({self.new_position})"
            )
        _require_shift_tuple(value=self.shifted_entries, name="shifted_entries")
        if self.old_position == self.new_position and self.shifted_entries:
            raise ValueError("shifted_entries must be empty when old_position equals new_position")
        if self.old_position != self.new_position and not self.shifted_entries:
            raise ValueError("shifted_entries cannot be empty when old_position differs from new_position")

    @property
    def is_noop(self) -> bool:
        """Returns True when the application remained at its original waitlist position."""
        return self.old_position == self.new_position


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolveApplicationResult:
    """Result of transitioning an application to accepted, rejected, or user-cancelled status."""

    application: GuildApplication
    previous_status: GuildApplicationStatus
    previous_waitlist_position: int | None = None
    compacted_waitlist_shifts: tuple[WaitlistPositionShift, ...] = ()

    def __post_init__(self) -> None:
        _require_instance(value=self.application, expected_type=GuildApplication, name="application")
        if self.application.status not in _USER_RESOLVED_STATUSES:
            raise ValueError(
                f"ResolveApplicationResult application status must be accepted, rejected, or user_cancelled, "
                f"got {_format_status_value(self.application.status)}"
            )
        if not is_enum_member(self.previous_status, GuildApplicationStatus):
            raise ValueError("previous_status must be a GuildApplicationStatus member")
        if self.previous_status not in ACTIVE_GUILD_APPLICATION_STATUSES:
            raise ValueError(
                f"ResolveApplicationResult previous_status must be an active status, got {self.previous_status.value!r}"
            )
        _require_shift_tuple(value=self.compacted_waitlist_shifts, name="compacted_waitlist_shifts")
        if self.previous_status in WAITLIST_GUILD_APPLICATION_STATUSES:
            if self.previous_waitlist_position is None:
                raise ValueError(
                    f"previous_waitlist_position is required when previous_status is {self.previous_status.value!r}"
                )
            _require_waitlist_position_range(
                value=self.previous_waitlist_position,
                name="previous_waitlist_position",
            )
        else:
            if self.previous_waitlist_position is not None:
                raise ValueError(
                    f"previous_waitlist_position must be None when previous_status is {self.previous_status.value!r}"
                )
            if self.compacted_waitlist_shifts:
                raise ValueError(
                    "compacted_waitlist_shifts must be empty when previous_status is not a waitlist status"
                )


@dataclass(frozen=True, slots=True, kw_only=True)
class AttachDecisionThreadResult:
    """Result of attempting to attach a freshly created decision thread to a resolved application."""

    application: GuildApplication
    attached: bool
    blocked_by_reapply: bool = False

    def __post_init__(self) -> None:
        _require_instance(value=self.application, expected_type=GuildApplication, name="application")
        if self.application.status not in RESOLVED_DECISION_GUILD_APPLICATION_STATUSES:
            raise ValueError(
                f"AttachDecisionThreadResult application status must be accepted or rejected, "
                f"got {_format_status_value(self.application.status)}"
            )
        _require_bool(value=self.attached, name="attached")
        _require_bool(value=self.blocked_by_reapply, name="blocked_by_reapply")
        if self.attached and self.blocked_by_reapply:
            raise ValueError("attached and blocked_by_reapply cannot both be True")
