"""Pure schema, cap, and lifecycle constants/enums for guild applications."""

from enum import StrEnum
from typing import Final

GUILD_APPLICATIONS_MAX_GUILDS: Final[int] = 10
GUILD_APPLICATIONS_MAX_QUESTIONS: Final[int] = 50
GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION: Final[int] = 25
GUILD_APPLICATIONS_MAX_WAITLIST_SIZE: Final[int] = 100
MAX_LIVE_THREAD_POSITION_UPDATES: Final[int] = 25

GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH: Final[int] = 1_000
GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH: Final[int] = 500
GUILD_APPLICATION_TEMPLATE_MAX_LENGTH: Final[int] = 1_000
GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH: Final[int] = 1_000
GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH: Final[int] = 1_000
GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH: Final[int] = 17
GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH: Final[int] = 100
GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH: Final[int] = 100
GUILD_APPLICATION_TRANSCRIPT_FILENAME_PATTERN: Final[str] = r"^[A-Za-z0-9._-]+$"
DISCORD_THREAD_NAME_MAX_LENGTH: Final[int] = 100


class GuildApplicationRoleAction(StrEnum):
    """Role mutation actions configured for accepted or rejected guild applications."""

    ACCEPT_ADD = "accept_add"
    ACCEPT_REMOVE = "accept_remove"
    REJECT_ADD = "reject_add"
    REJECT_REMOVE = "reject_remove"


class GuildApplicationStatus(StrEnum):
    """Lifecycle states persisted on a guild application."""

    DRAFT = "draft"
    OPEN = "open"
    WAITLIST_PENDING = "waitlist_pending"
    WAITLISTED = "waitlisted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    USER_CANCELLED = "user_cancelled"
    GUILD_REMOVED = "guild_removed"


class GuildApplicationDraftStep(StrEnum):
    """In-progress onboarding steps for a `draft` guild application."""

    AWAITING_PREREQS = "awaiting_prereqs"
    AWAITING_ANSWERS = "awaiting_answers"


class GuildApplicationResolutionReason(StrEnum):
    """Structured resolution subtypes recorded when an application reaches a terminal state."""

    APPLICANT_CANCELLED = "applicant_cancelled"
    DECLINED_WAITLIST = "declined_waitlist"
    WAITLIST_TIMEOUT = "waitlist_timeout"
    LEFT_SERVER = "left_server"
    DRAFT_TIMEOUT = "draft_timeout"
    THREAD_DELETED = "thread_deleted"
    GUILD_REMOVED = "guild_removed"
    BYPASSED = "bypassed"


ACTIVE_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.DRAFT,
    GuildApplicationStatus.OPEN,
    GuildApplicationStatus.WAITLIST_PENDING,
    GuildApplicationStatus.WAITLISTED,
)
SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.OPEN,
    GuildApplicationStatus.WAITLIST_PENDING,
    GuildApplicationStatus.WAITLISTED,
)
WAITLIST_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.WAITLIST_PENDING,
    GuildApplicationStatus.WAITLISTED,
)
RESOLVED_DECISION_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
)
TERMINAL_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
    GuildApplicationStatus.USER_CANCELLED,
    GuildApplicationStatus.GUILD_REMOVED,
)
MANUAL_WAITLIST_ALLOWED_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.WAITLISTED,
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
    GuildApplicationStatus.USER_CANCELLED,
    GuildApplicationStatus.GUILD_REMOVED,
)
THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES: Final[tuple[GuildApplicationStatus, ...]] = (
    GuildApplicationStatus.WAITLISTED,
    GuildApplicationStatus.ACCEPTED,
    GuildApplicationStatus.REJECTED,
)
