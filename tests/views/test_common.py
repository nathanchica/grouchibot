from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from db.errors import AccessCheckLookupError, DatabaseUnavailableError, TimeoutLookupError
from db.models import ServerConfig
from services.common import UserAccessRestriction
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from views import common as common_views
from views.common import (
    BLOCKED_ROLE_NOTICE,
    CALLER_ONLY_CONTROL_ERROR,
    authorize_admin_config,
    authorize_admin_interaction,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    format_restriction_notice,
    format_timeout_notice,
    sanitize_db_error_message,
)


def _make_interaction(*, guild_id: int | None = 1, user_id: int = 10) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = SimpleNamespace(id=user_id)
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        send_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(guild=guild, user=user, response=response, followup=followup)


def test_format_timeout_and_restriction_notices_and_sanitize_db_error_message() -> None:
    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    expected_timeout = f"You are timed out from using bot commands until <t:{int(expires_at.timestamp())}:F>."
    assert format_timeout_notice(expires_at=expires_at) == expected_timeout
    assert (
        format_restriction_notice(restriction=UserAccessRestriction(reason="timeout", expires_at=expires_at))
        == expected_timeout
    )
    assert format_restriction_notice(restriction=UserAccessRestriction(reason="blocked_role")) == BLOCKED_ROLE_NOTICE
    assert "role" not in BLOCKED_ROLE_NOTICE.lower()
    assert "blocked" not in BLOCKED_ROLE_NOTICE.lower()
    with pytest.raises(ValueError, match="expires_at is required"):
        format_restriction_notice(restriction=SimpleNamespace(reason="timeout", expires_at=None))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Unsupported restriction reason"):
        format_restriction_notice(restriction=SimpleNamespace(reason="other", expires_at=None))  # type: ignore[arg-type]

    assert sanitize_db_error_message(err=DatabaseUnavailableError("down"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=TimeoutError("timed out"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=ValueError("bad"), fallback="custom") == "custom"


async def test_authorize_caller_interaction_rejects_dm_wrong_caller_lookup_error_and_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(common_views, "send_ephemeral_notice", fake_send_notice)

    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=None, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=99),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=99),  # type: ignore[arg-type]
        author_id=10,
        db=db,
        caller_error="Custom caller error.",
    )

    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(side_effect=TimeoutLookupError("db err")),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(side_effect=AccessCheckLookupError("db err")),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(return_value=UserAccessRestriction(reason="timeout", expires_at=expires_at)),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(return_value=UserAccessRestriction(reason="blocked_role")),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    assert notices == [
        GUILD_ONLY_ERROR,
        CALLER_ONLY_CONTROL_ERROR,
        "Custom caller error.",
        GENERIC_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
        BLOCKED_ROLE_NOTICE,
    ]


async def test_authorize_guild_user_interaction_allows_any_unrestricted_guild_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(common_views, "send_ephemeral_notice", fake_send_notice)

    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=None, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(side_effect=AccessCheckLookupError("db err")),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(return_value=UserAccessRestriction(reason="timeout", expires_at=expires_at)),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "get_user_access_restriction",
        AsyncMock(return_value=UserAccessRestriction(reason="blocked_role")),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(common_views, "get_user_access_restriction", AsyncMock(return_value=None))
    assert await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=999),  # type: ignore[arg-type]
        db=db,
    )

    assert notices == [
        GUILD_ONLY_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
        BLOCKED_ROLE_NOTICE,
    ]


async def test_authorize_caller_interaction_allows_valid_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    send_notice = AsyncMock()
    monkeypatch.setattr(common_views, "send_ephemeral_notice", send_notice)
    monkeypatch.setattr(common_views, "get_user_access_restriction", AsyncMock(return_value=None))

    allowed = await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    assert allowed is True
    send_notice.assert_not_awaited()


async def test_authorize_admin_config_and_interaction_handle_caller_perms_db_and_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    interaction = _make_interaction(guild_id=123, user_id=10)
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(common_views, "send_ephemeral_notice", fake_send_notice)
    monkeypatch.setattr(common_views, "get_user_access_restriction", AsyncMock(return_value=None))

    wrong_user_config = await authorize_admin_config(
        interaction=_make_interaction(guild_id=123, user_id=99),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )
    assert wrong_user_config is None

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_admin_config(interaction=interaction, author_id=10, db=db) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=DatabaseUnavailableError("down")))
    assert await authorize_admin_config(interaction=interaction, author_id=10, db=db) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=RuntimeError("corrupt")))
    assert await authorize_admin_config(interaction=interaction, author_id=10, db=db) is None  # type: ignore[arg-type]

    assert notices == [
        CALLER_ONLY_CONTROL_ERROR,
        ADMIN_PERMISSION_ERROR,
        GENERIC_ERROR,
        CONFIG_LOAD_ERROR,
    ]

    expected_config = ServerConfig(server_id="123")
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(return_value=expected_config))
    assert await authorize_admin_config(interaction=interaction, author_id=10, db=db) is expected_config  # type: ignore[arg-type]
    assert await authorize_admin_interaction(interaction=interaction, author_id=10, db=db) is True  # type: ignore[arg-type]
