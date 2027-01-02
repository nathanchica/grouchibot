"""Persistence exception hierarchy for the guild applications data layer."""

from typing import Literal

from data.common.errors import DuplicateRecordError, RoleOverlapError
from domain.guild_applications.constants import GuildApplicationRoleAction


class GuildApplicationsDataError(Exception):
    """Base class for all guild applications data-layer exceptions."""


class GuildApplicationsGuildCapacityError(GuildApplicationsDataError, ValueError):
    """Raised when registering a guild would exceed the per-server configured guild limit."""

    def __init__(
        self,
        *,
        max_guilds: int,
        current_count: int,
        requested_count: int = 1,
    ) -> None:
        self.max_guilds = max_guilds
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Server cannot configure more than {max_guilds} application guilds")


class GuildApplicationWaitlistCapacityError(GuildApplicationsDataError, ValueError):
    """Raised when placing an applicant on a waitlist would exceed the per-guild waitlist cap."""

    def __init__(
        self,
        *,
        max_waitlist_size: int,
        current_count: int,
        requested_count: int = 1,
    ) -> None:
        self.max_waitlist_size = max_waitlist_size
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Guild waitlist cannot exceed {max_waitlist_size} applicants")


class GuildApplicationWaitlistPositionError(GuildApplicationsDataError, ValueError):
    """Raised when a requested waitlist reorder position falls outside the current `1..total` range."""

    def __init__(
        self,
        *,
        requested_position: int,
        current_total: int,
    ) -> None:
        self.requested_position = requested_position
        self.current_total = current_total
        super().__init__(
            f"Waitlist position '{requested_position}' is out of range for waitlist size '{current_total}'"
        )


class GuildApplicationChannelImmutableError(GuildApplicationsDataError, ValueError):
    """Raised when attempting to reassign or clear an immutable stateful channel slot once bound."""

    def __init__(
        self,
        *,
        channel_slot: str,
        current_channel_id: int,
        requested_channel_id: int | None,
    ) -> None:
        self.channel_slot = channel_slot
        self.current_channel_id = current_channel_id
        self.requested_channel_id = requested_channel_id
        super().__init__(
            f"Channel slot '{channel_slot}' is already bound to '{current_channel_id}' and cannot be changed"
        )


class GuildApplicationChannelConflictError(GuildApplicationsDataError, DuplicateRecordError):
    """Raised when a Discord channel violates per-server uniqueness or cross-slot isolation rules."""

    def __init__(
        self,
        *,
        channel_id: int,
        target_slot: str,
        conflicting_slot: str,
        conflicting_guild_config_id: int | None = None,
    ) -> None:
        self.channel_id = channel_id
        self.target_slot = target_slot
        self.conflicting_slot = conflicting_slot
        self.conflicting_guild_config_id = conflicting_guild_config_id
        if conflicting_guild_config_id is not None:
            message = (
                f"Channel '{channel_id}' for '{target_slot}' conflicts with '{conflicting_slot}' "
                f"on guild config '{conflicting_guild_config_id}'"
            )
        else:
            message = f"Channel '{channel_id}' for '{target_slot}' conflicts with '{conflicting_slot}'"
        super().__init__(message)


class GuildApplicationRoleCapacityError(GuildApplicationsDataError, ValueError):
    """Raised when a role action list exceeds the maximum allowed roles per action."""

    def __init__(
        self,
        *,
        action_kind: GuildApplicationRoleAction,
        max_roles: int,
        requested_count: int,
    ) -> None:
        self.action_kind = action_kind
        self.max_roles = max_roles
        self.requested_count = requested_count
        super().__init__(f"Role action '{action_kind.value}' cannot exceed {max_roles} roles (got {requested_count})")


class GuildApplicationRoleOverlapError(GuildApplicationsDataError, RoleOverlapError):
    """Raised when add and remove role lists overlap for the same accept or reject outcome."""

    def __init__(
        self,
        *,
        outcome: Literal["accept", "reject"],
        overlapping_role_ids: tuple[int, ...],
    ) -> None:
        self.outcome = outcome
        self.overlapping_role_ids = overlapping_role_ids
        role_list = ", ".join(str(role_id) for role_id in overlapping_role_ids)
        super().__init__(f"{outcome.title()} add and remove role lists cannot overlap (roles: {role_list})")


class GuildApplicationWaitlistRoleConflictError(GuildApplicationsDataError, RoleOverlapError):
    """Raised when the server Waitlist Role overlaps with a guild's accept or reject role list."""

    def __init__(
        self,
        *,
        role_id: int,
        conflicting_guild_config_id: int,
        conflicting_action_kind: GuildApplicationRoleAction,
    ) -> None:
        self.role_id = role_id
        self.conflicting_guild_config_id = conflicting_guild_config_id
        self.conflicting_action_kind = conflicting_action_kind
        super().__init__(
            f"Waitlist role '{role_id}' conflicts with '{conflicting_action_kind.value}' "
            f"on guild config '{conflicting_guild_config_id}'"
        )


class GuildApplicationQuestionCapacityError(GuildApplicationsDataError, ValueError):
    """Raised when replacing a guild's questions with more than the configured maximum."""

    def __init__(
        self,
        *,
        max_questions: int,
        requested_count: int,
    ) -> None:
        self.max_questions = max_questions
        self.requested_count = requested_count
        super().__init__(f"Guild cannot configure more than {max_questions} questions (got {requested_count})")


class ActiveGuildApplicationExistsError(GuildApplicationsDataError, DuplicateRecordError):
    """Raised when creating an application while the applicant already has an active one for that guild."""

    def __init__(
        self,
        *,
        server_id: int,
        world: str,
        normalized_guild_name: str,
        applicant_user_id: int,
    ) -> None:
        self.server_id = server_id
        self.world = world
        self.normalized_guild_name = normalized_guild_name
        self.applicant_user_id = applicant_user_id
        super().__init__(
            f"Applicant '{applicant_user_id}' already has an active application for "
            f"'{world}:{normalized_guild_name}' in server '{server_id}'"
        )


class GuildApplicationThreadAlreadyAssignedError(GuildApplicationsDataError, DuplicateRecordError):
    """Raised when attaching a Discord thread ID that is already bound to another application."""

    def __init__(self, *, thread_id: int) -> None:
        self.thread_id = thread_id
        super().__init__(f"Thread '{thread_id}' is already assigned to another guild application")


class GuildApplicationGuildConfigNotFoundError(GuildApplicationsDataError, ValueError):
    """Raised when creating an application whose `guild_config_id` is missing or belongs to another guild."""

    def __init__(
        self,
        *,
        guild_config_id: int,
        server_id: int,
        world: str,
        normalized_guild_name: str,
    ) -> None:
        self.guild_config_id = guild_config_id
        self.server_id = server_id
        self.world = world
        self.normalized_guild_name = normalized_guild_name
        super().__init__(
            f"Guild config '{guild_config_id}' was not found for '{world}:{normalized_guild_name}' "
            f"in server '{server_id}'"
        )
