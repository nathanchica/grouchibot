from datetime import UTC, datetime

from discord import app_commands
from discord.ext import commands

from core.command_errors import (
    DatabaseUnavailableCheckFailure,
    RestrictionVerificationCheckFailure,
    UserRestrictedCheckFailure,
)
from services.common import BlockedRoleRestriction, TimeoutRestriction


def test_user_restricted_check_failure_formats_blocked_role_and_timeout_labels() -> None:
    blocked = BlockedRoleRestriction()
    blocked_exc = UserRestrictedCheckFailure(restriction=blocked)
    assert blocked_exc.restriction == blocked
    assert str(blocked_exc) == "User is restricted from bot commands (blocked_role)"

    expires_at = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    timeout = TimeoutRestriction(expires_at=expires_at)
    timeout_exc = UserRestrictedCheckFailure(restriction=timeout)
    assert timeout_exc.restriction == timeout
    assert str(timeout_exc) == "User is restricted from bot commands (timeout)"


def test_shared_check_failures_inherit_both_discord_check_failure_bases() -> None:
    for exc in (
        UserRestrictedCheckFailure(restriction=BlockedRoleRestriction()),
        DatabaseUnavailableCheckFailure("db down"),
        RestrictionVerificationCheckFailure("verify failed"),
    ):
        assert isinstance(exc, commands.CheckFailure)
        assert isinstance(exc, app_commands.CheckFailure)
