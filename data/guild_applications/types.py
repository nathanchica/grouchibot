"""ORM-bearing frozen mutation result types for guild applications."""

from __future__ import annotations

from dataclasses import dataclass

from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationStatus,
)
from domain.guild_applications.models import WaitlistPositionShift, require_waitlist_position
from utils.validation import is_enum_member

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
        require_waitlist_position(value=self.waitlist_total, name="waitlist_total")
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
        require_waitlist_position(value=self.waitlist_total, name="waitlist_total")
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
        require_waitlist_position(value=self.total, name="total")
        require_waitlist_position(value=self.old_position, name="old_position")
        require_waitlist_position(value=self.new_position, name="new_position")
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
            require_waitlist_position(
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
