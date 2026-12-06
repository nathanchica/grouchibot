from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from db.errors import DatabaseUnavailableError, TimeoutLookupError
from db.models import ServerConfig
from services.errors import AdminPermissionError
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.duration import DurationErrorCode, DurationErrorContext
from views import common as common_views
from views.common import (
    CALLER_ONLY_CONTROL_ERROR,
    authorize_admin_config,
    authorize_admin_interaction,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    format_duration_error,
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


def test_format_timeout_notice_and_sanitize_db_error_message() -> None:
    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    assert format_timeout_notice(expires_at=expires_at) == (
        f"You are timed out from using bot commands until <t:{int(expires_at.timestamp())}:F>."
    )

    assert sanitize_db_error_message(err=DatabaseUnavailableError("down"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=TimeoutError("timed out"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=ValueError("bad"), fallback="custom") == "custom"


async def test_authorize_caller_interaction_rejects_dm_wrong_caller_lookup_error_and_active_timeout(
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

    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views, "fetch_active_timeout", AsyncMock(return_value=SimpleNamespace(expires_at=expires_at))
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
        format_timeout_notice(expires_at=expires_at),
    ]


async def test_authorize_guild_user_interaction_allows_any_non_timed_out_guild_user(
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

    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "fetch_active_timeout",
        AsyncMock(return_value=SimpleNamespace(expires_at=expires_at)),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))
    assert await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=999),  # type: ignore[arg-type]
        db=db,
    )

    assert notices == [
        GUILD_ONLY_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
    ]


async def test_authorize_caller_interaction_allows_valid_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    send_notice = AsyncMock()
    monkeypatch.setattr(common_views, "send_ephemeral_notice", send_notice)
    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))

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
    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))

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


_DURATION_ERROR_FORMAT_CASES: list[tuple[DurationErrorCode, DurationErrorContext | None, str]] = [
    (
        DurationErrorCode.MISSING,
        None,
        "Please specify a temporary duration (e.g. `30m`, `1h 30m`, or `2d`).",
    ),
    (
        DurationErrorCode.MISSING_UNIT,
        DurationErrorContext(raw_value="15"),
        "Please include a time unit with `15` (e.g. `30m`, `1h 30m`, or `2d`).",
    ),
    (
        DurationErrorCode.UNPARSEABLE,
        DurationErrorContext(raw_value="soon"),
        "Could not understand duration `soon`. Try something like `30m`, `1h 30m`, or `2d`.",
    ),
    (
        DurationErrorCode.NON_POSITIVE,
        DurationErrorContext(),
        "Temporary duration must be greater than zero.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(),
        "Temporary duration must be at least 1 minute.",
    ),
    (
        DurationErrorCode.TOO_LONG,
        DurationErrorContext(),
        "Temporary duration cannot exceed 5 years.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(min_seconds=1, max_seconds=None),
        "Temporary duration must be at least 1 second.",
    ),
    (
        DurationErrorCode.TOO_SHORT,
        DurationErrorContext(min_seconds=30, max_seconds=7200),
        "Temporary duration must be at least 30 seconds.",
    ),
    (
        DurationErrorCode.TOO_LONG,
        DurationErrorContext(min_seconds=30, max_seconds=7200),
        "Temporary duration cannot exceed 2 hours.",
    ),
]


@pytest.mark.parametrize(
    ("code", "context", "expected"),
    _DURATION_ERROR_FORMAT_CASES,
)
def test_format_duration_error_handles_all_codes(
    code: DurationErrorCode,
    context: DurationErrorContext | None,
    expected: str,
) -> None:
    assert (
        format_duration_error(
            code=code,
            context=context,
            label="Temporary",
            examples="`30m`, `1h 30m`, or `2d`",
        )
        == expected
    )


def test_format_duration_error_covers_every_enum_code() -> None:
    covered = {code for code, _, _ in _DURATION_ERROR_FORMAT_CASES}
    assert covered == set(DurationErrorCode)
