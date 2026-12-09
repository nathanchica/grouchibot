from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from db.constants import DEFAULT_EMBED_COLOR
from db.errors import DatabaseUnavailableError, ServerConfigLookupError, TimeoutLookupError
from db.models import ServerConfig
from services.common import UserRestriction
from services.errors import AdminPermissionError, RestrictionVerificationError
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    BOT_ACCESS_DENIED_ERROR,
    CONFIG_LOAD_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.duration import DurationErrorCode, DurationErrorContext
from views import common as common_views
from views.common import (
    CALLER_ONLY_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_admin_config,
    authorize_admin_interaction,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    format_duration_error,
    format_timeout_notice,
    format_user_restriction_notice,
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
    assert format_user_restriction_notice(restriction=UserRestriction.blocked_role()) == BOT_ACCESS_DENIED_ERROR
    assert format_user_restriction_notice(restriction=UserRestriction.timeout(expires_at=expires_at)) == (
        format_timeout_notice(expires_at=expires_at)
    )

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

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=ServerConfigLookupError("cfg err"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.timeout(expires_at=expires_at)),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.blocked_role()),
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
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
        BOT_ACCESS_DENIED_ERROR,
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

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.timeout(expires_at=expires_at)),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.blocked_role()),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
        db=db,
    )

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    assert await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=999),  # type: ignore[arg-type]
        db=db,
    )

    assert notices == [
        GUILD_ONLY_ERROR,
        GENERIC_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
        BOT_ACCESS_DENIED_ERROR,
    ]


async def test_authorize_caller_interaction_allows_valid_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    send_notice = AsyncMock()
    monkeypatch.setattr(common_views, "send_ephemeral_notice", send_notice)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))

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
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))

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


def test_view_context_factories_backfill_and_to_guild_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from utils.experimentation import FeatureFlag

    db = MagicMock()
    bot = MagicMock()
    bot.db = db
    guild = SimpleNamespace(id=111)
    user = SimpleNamespace(id=222)

    with pytest.raises(TypeError, match="author_id must be an int"):
        ViewContext(db=db, author_id=True)

    ix = SimpleNamespace(guild=guild, user=user, client=bot)
    from_ix = ViewContext.from_interaction(db=db, interaction=ix, embed_color=0xABCDEF)  # type: ignore[arg-type]
    assert from_ix.db is db
    assert from_ix.author_id == 222
    assert from_ix.embed_color == 0xABCDEF
    assert from_ix.guild is guild
    assert from_ix.bot is bot

    cmd = SimpleNamespace(guild=guild, author=user, bot=bot)
    from_cmd = ViewContext.from_command(context=cmd)  # type: ignore[arg-type]
    assert from_cmd.db is db
    assert from_cmd.author_id == 222
    assert from_cmd.embed_color == DEFAULT_EMBED_COLOR.hex_value
    assert from_cmd.guild is guild
    assert from_cmd.bot is bot

    override_db = MagicMock()
    from_cmd_override = ViewContext.from_command(
        context=SimpleNamespace(guild=None, author=user, bot=None),  # type: ignore[arg-type]
        db=override_db,
    )
    assert from_cmd_override.db is override_db
    assert from_cmd_override.guild is None

    default_pg_cmd = ViewContext.from_command(
        context=SimpleNamespace(guild=guild, author=user, bot=SimpleNamespace(db=None)),  # type: ignore[arg-type]
    )
    assert default_pg_cmd.db is None

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
    with pytest.raises(RuntimeError, match="Database handle is unavailable"):
        ViewContext.from_command(context=SimpleNamespace(guild=guild, author=user, bot=SimpleNamespace(db=None)))  # type: ignore[arg-type]
    monkeypatch.delenv(FeatureFlag.USE_POSTGRES.value, raising=False)

    unset_ctx = ViewContext(db=db, author_id=222)
    with pytest.raises(ValueError, match="guild is required"):
        unset_ctx.to_guild_context()

    refreshed = unset_ctx.with_interaction(interaction=ix)  # type: ignore[arg-type]
    assert refreshed.guild is guild
    assert refreshed.bot is bot
    assert refreshed.with_interaction(interaction=ix) is refreshed  # type: ignore[arg-type]

    new_guild = SimpleNamespace(id=111)
    other_bot = MagicMock()
    populated_ix = SimpleNamespace(guild=new_guild, user=user, client=other_bot)
    updated = from_ix.with_interaction(interaction=populated_ix)  # type: ignore[arg-type]
    assert updated.guild is new_guild
    assert updated.bot is bot

    guildless_ix = SimpleNamespace(guild=None, user=user, client=other_bot)
    assert from_ix.with_interaction(interaction=guildless_ix) is from_ix  # type: ignore[arg-type]
    backfilled_bot = ViewContext(db=db, author_id=222, guild=guild).with_interaction(interaction=guildless_ix)  # type: ignore[arg-type]
    assert backfilled_bot.guild is guild
    assert backfilled_bot.bot is other_bot

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    guild_ctx = unset_ctx.to_guild_context(interaction=ix, now=t0)  # type: ignore[arg-type]
    assert guild_ctx.db is db
    assert guild_ctx.guild_id == 111
    assert guild_ctx.guild is guild
    assert guild_ctx.bot is bot
    assert guild_ctx.now == t0

    class _DummyView(ViewContextMixin):
        def __init__(self, *, view_ctx: ViewContext) -> None:
            self.view_ctx = view_ctx

    dummy = _DummyView(view_ctx=from_ix)
    assert dummy.db is db
    assert dummy.author_id == 222
    assert dummy.embed_color == 0xABCDEF
    assert dummy.guild is guild
    assert dummy.bot is bot

    sync_dummy = _DummyView(view_ctx=ViewContext(db=db, author_id=222, embed_color=0xABCDEF))
    synced_ctx = sync_dummy.sync_guild_context(interaction=ix, now=t0)  # type: ignore[arg-type]
    assert sync_dummy.guild is guild
    assert sync_dummy.bot is bot
    assert synced_ctx.db is db
    assert synced_ctx.guild_id == 111
    assert synced_ctx.guild is guild
    assert synced_ctx.bot is bot
    assert synced_ctx.now == t0

    resynced_ctx = sync_dummy.sync_guild_context(interaction=populated_ix)  # type: ignore[arg-type]
    assert sync_dummy.guild is new_guild
    assert sync_dummy.bot is bot
    assert resynced_ctx.guild is new_guild
    assert resynced_ctx.bot is bot
