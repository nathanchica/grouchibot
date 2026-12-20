from typing import assert_never

from discord import app_commands
from discord.ext import commands

from services.common import BlockedRoleRestriction, TimeoutRestriction, UserRestriction

# These errors are shared by mention commands (discord.ext.commands) and slash commands (discord.app_commands),
# so they inherit both CheckFailure bases. Each dispatcher (bot.on_command_error / tree.on_error) only ever
# receives its own surface, so the surface is implied by the handler rather than by the exception type.


def _restriction_label(restriction: UserRestriction) -> str:
    match restriction:
        case BlockedRoleRestriction():
            return "blocked_role"
        case TimeoutRestriction():
            return "timeout"
        case _ as unreachable:
            assert_never(unreachable)


class UserRestrictedCheckFailure(commands.CheckFailure, app_commands.CheckFailure):
    """Raised when a restricted user (blocked role or active timeout) attempts to invoke a command."""

    def __init__(self, *, restriction: UserRestriction) -> None:
        self.restriction = restriction
        super().__init__(f"User is restricted from bot commands ({_restriction_label(restriction)})")


class DatabaseUnavailableCheckFailure(commands.CheckFailure, app_commands.CheckFailure):
    """Raised when a command cannot run because the database is unavailable or unreachable."""


class RestrictionVerificationCheckFailure(commands.CheckFailure, app_commands.CheckFailure):
    """Raised when a command cannot verify member roles against a configured role blocklist."""
