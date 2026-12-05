from collections.abc import Sequence
from typing import Literal

from db.constants import (
    MAX_TEMP_PARTY_SECONDS,
    MIN_TEMP_PARTY_SECONDS,
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
)
from services.errors import ServiceError
from utils.duration import DurationReason

PARTY_ANNOUNCE_MAX_LENGTH = 1000

PartyNameErrorReason = Literal["missing", "too_long"]
PartyAliasErrorReason = Literal["missing", "invalid_format", "reserved"]
PartyTextErrorReason = Literal["too_long"]
PartyAnnouncementErrorReason = Literal["missing", "too_long"]
PartyParseReason = Literal[
    "missing_alias",
    "alias_first_usage",
    "unexpected_args",
    "unknown_action",
    "missing_targets",
    "multiple_targets",
    "too_many_targets",
    "role_target",
    "mass_mention_target",
    "invalid_target_usage",
    "missing_announcement",
]


class PartyServiceError(ServiceError):
    """Base exception for expected party domain, validation, and permission rule rejections."""


class PartyGuildOnlyError(PartyServiceError):
    """Raised when a party command or action is invoked outside of a server."""

    def __init__(self) -> None:
        super().__init__("Party commands can only be used within a server")


class InvalidPartyNameError(PartyServiceError, ValueError):
    """Raised when a party display name is missing or exceeds length limits."""

    def __init__(
        self,
        *,
        reason: PartyNameErrorReason,
        max_length: int = PARTY_NAME_MAX_LENGTH,
    ) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid party name ({reason})")


class InvalidPartyAliasError(PartyServiceError, ValueError):
    """Raised when a party alias is missing, malformed, or uses a reserved keyword."""

    def __init__(
        self,
        *,
        reason: PartyAliasErrorReason,
        alias: str | None = None,
        max_length: int = PARTY_ALIAS_MAX_LENGTH,
    ) -> None:
        self.reason = reason
        self.alias = alias
        self.max_length = max_length
        super().__init__(f"Invalid party alias ({reason})")


class InvalidPartyDescriptionError(PartyServiceError, ValueError):
    """Raised when a party description exceeds length limits or has an invalid type."""

    def __init__(
        self,
        *,
        reason: PartyTextErrorReason = "too_long",
        max_length: int = PARTY_DESCRIPTION_MAX_LENGTH,
    ) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid party description ({reason})")


class InvalidPartyBioError(PartyServiceError, ValueError):
    """Raised when a party member bio exceeds length limits or has an invalid type."""

    def __init__(
        self,
        *,
        reason: PartyTextErrorReason = "too_long",
        max_length: int = PARTY_BIO_MAX_LENGTH,
    ) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid party bio ({reason})")


class InvalidPartyDurationError(PartyServiceError, ValueError):
    """Raised when a temporary party duration string is malformed or outside allowed bounds."""

    def __init__(
        self,
        *,
        reason: DurationReason,
        raw_value: str | None = None,
        min_seconds: int = MIN_TEMP_PARTY_SECONDS,
        max_seconds: int = MAX_TEMP_PARTY_SECONDS,
    ) -> None:
        self.reason = reason
        self.raw_value = raw_value
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        super().__init__(f"Invalid temporary party duration ({reason})")


class InvalidPartyAnnouncementError(PartyServiceError, ValueError):
    """Raised when a party announcement message is empty or exceeds length limits."""

    def __init__(
        self,
        *,
        reason: PartyAnnouncementErrorReason,
        max_length: int = PARTY_ANNOUNCE_MAX_LENGTH,
    ) -> None:
        self.reason = reason
        self.max_length = max_length
        super().__init__(f"Invalid party announcement ({reason})")


class PartyParseError(PartyServiceError):
    """Raised when `@grouchibot party ...` mention arguments cannot be parsed."""

    def __init__(
        self,
        *,
        reason: PartyParseReason,
        action: str | None = None,
        alias: str | None = None,
        token: str | None = None,
        max_targets: int | None = None,
    ) -> None:
        self.reason = reason
        self.action = action
        self.alias = alias
        self.token = token
        self.max_targets = max_targets
        super().__init__(f"Invalid party command arguments ({reason})")


class PartyMemberNotFoundError(PartyServiceError):
    """Raised when a mentioned target user ID cannot be resolved to a current server member."""

    def __init__(self, *, user_id: int) -> None:
        self.user_id = user_id
        super().__init__(f"Could not find server member {user_id}")


class PartyBotTargetError(PartyServiceError):
    """Raised when a user targets a bot or system account in a party management command."""

    def __init__(self, *, action: str, is_system: bool = False) -> None:
        self.action = action
        self.is_system = is_system
        target_label = "system account" if is_system else "bot"
        super().__init__(f"Cannot {action} a {target_label} in a party")

    @classmethod
    def from_user(cls, *, user: object, action: str) -> "PartyBotTargetError":
        """Builds a `PartyBotTargetError` distinguishing bot accounts from Discord system accounts."""
        is_system = getattr(user, "system", False) is True and getattr(user, "bot", False) is not True
        return cls(action=action, is_system=is_system)


class PartyNotFoundError(PartyServiceError):
    """Raised when the requested party does not exist in the server."""

    def __init__(
        self,
        *,
        alias: str | None = None,
        party_id: str | None = None,
    ) -> None:
        self.alias = alias
        self.party_id = party_id
        label = alias if alias is not None else party_id
        super().__init__(f"Party {label!r} not found")


class PartyAlreadyExistsError(PartyServiceError):
    """Raised when creating or renaming a party collides with an existing server alias."""

    def __init__(self, *, alias: str) -> None:
        self.alias = alias
        super().__init__(f"Party alias {alias!r} already exists in this server")


class PartyPermissionError(PartyServiceError):
    """Raised when a user is neither a party leader nor a server admin for a privileged action."""

    def __init__(
        self,
        *,
        action: str,
        alias: str | None = None,
        is_leaderless: bool = False,
    ) -> None:
        self.action = action
        self.alias = alias
        self.is_leaderless = is_leaderless
        super().__init__(f"User lacks permission to {action} party {alias!r}")


class PrivatePartyJoinError(PartyServiceError):
    """Raised when a non-admin attempts to self-join a private party."""

    def __init__(self, *, alias: str) -> None:
        self.alias = alias
        super().__init__(f"Party {alias!r} is private")


class AlreadyPartyMemberError(PartyServiceError):
    """Raised when a user attempts to join a party they are already a member of."""

    def __init__(self, *, alias: str, user_id: str) -> None:
        self.alias = alias
        self.user_id = user_id
        super().__init__(f"User {user_id} is already a member of party {alias!r}")


class NotPartyMemberError(PartyServiceError):
    """Raised when a user attempts a member-only action for a party they are not in."""

    def __init__(
        self,
        *,
        alias: str,
        user_id: str,
        action: str | None = None,
    ) -> None:
        self.alias = alias
        self.user_id = user_id
        self.action = action
        super().__init__(f"User {user_id} is not a member of party {alias!r}")


class PartyTargetNotMemberError(PartyServiceError):
    """Raised when one or more remove/promote/demote target users are not active members of the party."""

    def __init__(
        self,
        *,
        alias: str,
        action: Literal["remove", "promote", "demote"],
        user_id: str | None = None,
        user_ids: Sequence[str] | None = None,
    ) -> None:
        if user_ids is not None:
            resolved_ids = tuple(dict.fromkeys(user_ids))
        elif user_id is not None:
            resolved_ids = (user_id,)
        else:
            resolved_ids = ()
        if not resolved_ids:
            raise ValueError("Either user_id or user_ids must contain at least one user ID")
        self.alias = alias
        self.user_ids = resolved_ids
        self.action = action
        joined = ", ".join(resolved_ids)
        super().__init__(f"Target user(s) {joined} not active member(s) of party {alias!r}")

    @property
    def user_id(self) -> str:
        """Returns the first target user ID."""
        return self.user_ids[0]


class PartyTemporaryLeaderError(PartyServiceError):
    """Raised when attempting to promote one or more temporary party members to leader."""

    def __init__(
        self,
        *,
        alias: str,
        user_ids: Sequence[str],
    ) -> None:
        resolved_ids = tuple(dict.fromkeys(user_ids))
        if not resolved_ids:
            raise ValueError("user_ids must contain at least one user ID")
        self.alias = alias
        self.user_ids = resolved_ids
        joined = ", ".join(resolved_ids)
        super().__init__(f"Temporary member(s) {joined} cannot be promoted to leader of party {alias!r}")


class PartyCapacityReachedError(PartyServiceError):
    """Raised when adding or joining members would exceed the party's member limit."""

    def __init__(
        self,
        *,
        max_members: int = PARTY_MAX_MEMBERS,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_members = max_members
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Party cannot exceed {max_members} members")


class PartyLeaderCapacityReachedError(PartyServiceError):
    """Raised when promoting members would exceed the party's leader limit."""

    def __init__(
        self,
        *,
        max_leaders: int = PARTY_MAX_LEADERS,
        current_count: int | None = None,
        requested_count: int | None = None,
    ) -> None:
        self.max_leaders = max_leaders
        self.current_count = current_count
        self.requested_count = requested_count
        super().__init__(f"Party cannot exceed {max_leaders} leaders")
