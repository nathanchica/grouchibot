import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic import ValidationError

from data.server_config.constants import DEFAULT_EMBED_COLOR
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
    UserRestriction,
)
from services.errors import (
    AdminPermissionError,
    DatabaseUnavailableError,
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from tests.factories import make_server_config
from utils import interactions as utils_interactions
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    BOT_ACCESS_DENIED_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
    SERVER_CONFIG_LOAD_ERROR,
)
from utils.duration import DurationErrorCode, DurationErrorContext
from utils.interactions import DeferredNoticeMode
from views import common as common_views
from views.common import (
    CALLER_ONLY_APPLICANT_CONTROL_ERROR,
    CALLER_ONLY_CONTROL_ERROR,
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    MAX_USER_DISPLAY_NAME_LENGTH,
    ViewContext,
    ViewContextMixin,
    authorize_admin_interaction,
    authorize_admin_server_config,
    authorize_applicant_interaction,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    authorize_shared_admin_interaction,
    authorize_shared_admin_server_config,
    build_paginated_card_items,
    build_user_allowed_mentions,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_admin_server_config,
    defer_and_authorize_applicant_interaction,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
    defer_and_authorize_shared_admin_interaction,
    defer_and_authorize_shared_admin_server_config,
    edit_view_from_interaction,
    format_duration_error,
    format_pagination_footer,
    format_select_option_text,
    format_timeout_notice,
    format_user_display_name,
    format_user_profile_link,
    format_user_restriction_notice,
    format_validation_error_messages,
    precheck_interaction_guild_caller,
    require_positive_int,
    safe_edit_layout_view,
    sanitize_db_error_message,
    send_modal_validation_error_notice,
)


def _make_interaction(*, guild_id: int | None = 1, user_id: int = 10) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = SimpleNamespace(id=user_id)
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


def test_format_timeout_notice_and_sanitize_db_error_message() -> None:
    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    assert format_timeout_notice(expires_at=expires_at) == (
        f"You are timed out from using bot commands until <t:{int(expires_at.timestamp())}:F>."
    )
    assert format_user_restriction_notice(restriction=BlockedRoleRestriction()) == BOT_ACCESS_DENIED_ERROR
    assert format_user_restriction_notice(restriction=TimeoutRestriction(expires_at=expires_at)) == (
        format_timeout_notice(expires_at=expires_at)
    )

    assert sanitize_db_error_message(err=DatabaseUnavailableError("down"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=TimeoutError("timed out"), fallback="custom") == GENERIC_ERROR
    assert sanitize_db_error_message(err=ValueError("bad"), fallback="custom") == "custom"


async def test_authorize_caller_interaction_rejects_dm_wrong_caller_lookup_error_and_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)

    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=None, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=99),  # type: ignore[arg-type]
        author_id=10,
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=99),  # type: ignore[arg-type]
        author_id=10,
        caller_error="Custom caller error.",
    )

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=ServerConfigLookupError("cfg err"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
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
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)

    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=None, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(
        common_views, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    assert await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=999),  # type: ignore[arg-type]
    )

    assert notices == [
        GUILD_ONLY_ERROR,
        GENERIC_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
        BOT_ACCESS_DENIED_ERROR,
    ]


async def test_authorize_caller_interaction_allows_valid_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    send_notice = AsyncMock()
    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", send_notice)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))

    allowed = await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    assert allowed is True
    send_notice.assert_not_awaited()


async def test_precheck_and_deferred_mode_auth_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    dm_ix = _make_interaction(guild_id=None, user_id=10)
    assert await precheck_interaction_guild_caller(interaction=dm_ix, author_id=10) is False  # type: ignore[arg-type]
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    wrong_ix = _make_interaction(guild_id=1, user_id=99)
    assert await precheck_interaction_guild_caller(interaction=wrong_ix, author_id=10) is False  # type: ignore[arg-type]
    wrong_ix.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)

    valid_ix = _make_interaction(guild_id=1, user_id=10)
    assert await precheck_interaction_guild_caller(interaction=valid_ix, author_id=10) is True  # type: ignore[arg-type]

    followup_notice = AsyncMock()
    ephemeral_edit = AsyncMock()
    monkeypatch.setattr(utils_interactions, "send_ephemeral_followup_notice", followup_notice)
    monkeypatch.setattr(utils_interactions, "edit_ephemeral_deferred_error", ephemeral_edit)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
    assert (
        await authorize_caller_interaction(
            interaction=valid_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
        )
        is False
    )
    followup_notice.assert_awaited_once_with(interaction=valid_ix, message=BOT_ACCESS_DENIED_ERROR)

    mock_deferred_check = AsyncMock(side_effect=TimeoutLookupError("db down"))
    monkeypatch.setattr(common_views, "check_user_restriction", mock_deferred_check)
    assert (
        await authorize_guild_user_interaction(
            interaction=valid_ix,  # type: ignore[arg-type]
            deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
        )
        is False
    )
    assert followup_notice.await_count == 2
    assert followup_notice.await_args_list[1].kwargs == {"interaction": valid_ix, "message": GENERIC_ERROR}
    assert mock_deferred_check.await_args is not None
    assert mock_deferred_check.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    mock_ephemeral_check = AsyncMock(side_effect=TimeoutLookupError("db down"))
    monkeypatch.setattr(common_views, "check_user_restriction", mock_ephemeral_check)
    assert (
        await authorize_caller_interaction(
            interaction=valid_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is False
    )
    ephemeral_edit.assert_awaited_once_with(interaction=valid_ix, message=GENERIC_ERROR)
    assert mock_ephemeral_check.await_args is not None
    assert mock_ephemeral_check.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    mock_undeferred_check = AsyncMock(return_value=None)
    monkeypatch.setattr(common_views, "check_user_restriction", mock_undeferred_check)
    assert (
        await authorize_caller_interaction(
            interaction=valid_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.NONE,
        )
        is True
    )
    assert mock_undeferred_check.await_args is not None
    assert "timeout" not in mock_undeferred_check.await_args.kwargs


async def test_authorize_admin_server_config_and_interaction_handle_caller_perms_db_and_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interaction = _make_interaction(guild_id=123, user_id=10)
    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))

    wrong_user_config = await authorize_admin_server_config(
        interaction=_make_interaction(guild_id=123, user_id=99),  # type: ignore[arg-type]
        author_id=10,
    )
    assert wrong_user_config is None

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=DatabaseUnavailableError("down")))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=RuntimeError("corrupt")))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    assert notices == [
        CALLER_ONLY_CONTROL_ERROR,
        ADMIN_PERMISSION_ERROR,
        GENERIC_ERROR,
        SERVER_CONFIG_LOAD_ERROR,
    ]

    expected_config = make_server_config(server_id=123)
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(return_value=expected_config))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is expected_config  # type: ignore[arg-type]
    assert await authorize_admin_interaction(interaction=interaction, author_id=10) is True  # type: ignore[arg-type]


async def test_defer_and_authorize_helpers_defer_after_precheck_and_route_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dm_ix = _make_interaction(guild_id=None, user_id=10)
    assert await defer_and_authorize_guild_user_interaction(interaction=dm_ix) is False  # type: ignore[arg-type]
    dm_ix.response.defer.assert_not_awaited()
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    wrong_caller_ix = _make_interaction(guild_id=1, user_id=99)
    assert (
        await defer_and_authorize_caller_interaction(
            interaction=wrong_caller_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is False
    )
    wrong_caller_ix.response.defer.assert_not_awaited()
    wrong_caller_ix.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)

    events: list[str] = []

    async def fake_check_restriction(**kwargs: object) -> UserRestriction | None:
        events.append("check")
        assert kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS
        return None

    ok_ix = _make_interaction(guild_id=1, user_id=10)
    orig_defer = ok_ix.response.defer

    async def recording_defer(*args: object, **kwargs: object) -> None:
        events.append("defer")
        await orig_defer(*args, **kwargs)

    ok_ix.response.defer = AsyncMock(side_effect=recording_defer)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=fake_check_restriction))

    assert await defer_and_authorize_guild_user_interaction(interaction=ok_ix) is True  # type: ignore[arg-type]
    assert events == ["defer", "check"]
    orig_defer.assert_awaited_once_with()

    # Already-deferred interaction skips duplicate defer and still routes precheck errors via deferred_mode.
    done_wrong_ix = _make_interaction(guild_id=1, user_id=99)
    done_wrong_ix.response.is_done.return_value = True
    assert (
        await defer_and_authorize_admin_interaction(
            interaction=done_wrong_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is False
    )
    done_wrong_ix.response.defer.assert_not_awaited()
    assert done_wrong_ix.edit_original_response.await_args.kwargs["content"] == CALLER_ONLY_CONTROL_ERROR

    # Admin helper defers ephemerally and routes AdminPermissionError via edit_original_response.
    admin_err_ix = _make_interaction(guild_id=123, user_id=10)
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert (
        await defer_and_authorize_admin_server_config(
            interaction=admin_err_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is None
    )
    admin_err_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert admin_err_ix.edit_original_response.await_args.kwargs["content"] == ADMIN_PERMISSION_ERROR

    expected_config = make_server_config(server_id=123)
    admin_ok_ix = _make_interaction(guild_id=123, user_id=10)
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(return_value=expected_config))
    assert (
        await defer_and_authorize_admin_server_config(
            interaction=admin_ok_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
        )
        is expected_config
    )
    admin_ok_ix.response.defer.assert_awaited_once_with(thinking=True)


_DURATION_ERROR_FORMAT_CASES: list[tuple[DurationErrorCode, DurationErrorContext | None, str]] = [
    (
        DurationErrorCode.MISSING,
        None,
        "Enter a temporary duration (e.g. `30m`, `1h 30m`, or `2d`).",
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


def test_view_context_factories_backfill_and_to_guild_context() -> None:
    bot = MagicMock()
    guild = SimpleNamespace(id=111)
    user = SimpleNamespace(id=222)

    bad_author_ids: tuple[Any, ...] = (True, "222", 2.5, float("nan"), None)
    for bad_author_id in bad_author_ids:
        with pytest.raises(TypeError, match="author_id must be an int"):
            ViewContext(author_id=bad_author_id)

    ix = SimpleNamespace(guild=guild, user=user, client=bot)
    from_ix = ViewContext.from_interaction(interaction=ix, embed_color=0xABCDEF)  # type: ignore[arg-type]
    assert from_ix.author_id == 222
    assert from_ix.embed_color == 0xABCDEF
    assert from_ix.guild is guild
    assert from_ix.bot is bot

    cmd = SimpleNamespace(guild=guild, author=user, bot=bot)
    from_cmd = ViewContext.from_command(context=cmd)  # type: ignore[arg-type]
    assert from_cmd.author_id == 222
    assert from_cmd.embed_color == DEFAULT_EMBED_COLOR.hex_value
    assert from_cmd.guild is guild
    assert from_cmd.bot is bot

    from_cmd_minimal = ViewContext.from_command(
        context=SimpleNamespace(guild=None, author=user, bot=None),  # type: ignore[arg-type]
    )
    assert from_cmd_minimal.guild is None

    unset_ctx = ViewContext(author_id=222)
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
    backfilled_bot = ViewContext(author_id=222, guild=guild).with_interaction(interaction=guildless_ix)  # type: ignore[arg-type]
    assert backfilled_bot.guild is guild
    assert backfilled_bot.bot is other_bot

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    guild_ctx = unset_ctx.to_guild_context(interaction=ix, curr_time=t0)  # type: ignore[arg-type]
    assert guild_ctx.guild_id == 111
    assert guild_ctx.guild is guild
    assert guild_ctx.bot is bot
    assert guild_ctx.curr_time == t0

    class _DummyView(ViewContextMixin):
        def __init__(self, *, view_ctx: ViewContext) -> None:
            self.view_ctx = view_ctx

    dummy = _DummyView(view_ctx=from_ix)
    assert dummy.author_id == 222
    assert dummy.embed_color == 0xABCDEF
    assert dummy.guild is guild
    assert dummy.bot is bot

    sync_dummy = _DummyView(view_ctx=ViewContext(author_id=222, embed_color=0xABCDEF))
    synced_ctx = sync_dummy.sync_guild_context(interaction=ix, curr_time=t0)  # type: ignore[arg-type]
    assert sync_dummy.guild is guild
    assert sync_dummy.bot is bot
    assert synced_ctx.guild_id == 111
    assert synced_ctx.guild is guild
    assert synced_ctx.bot is bot
    assert synced_ctx.curr_time == t0

    resynced_ctx = sync_dummy.sync_guild_context(interaction=populated_ix)  # type: ignore[arg-type]
    assert sync_dummy.guild is new_guild
    assert sync_dummy.bot is bot
    assert resynced_ctx.guild is new_guild
    assert resynced_ctx.bot is bot


async def test_ui_interaction_metrics_and_dau_recorded_post_authorization_and_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import discord

    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(common_views, "send_deferred_ephemeral_notice", AsyncMock())

    # 1. Restricted user is NOT counted in ui.component.invoked or DAU
    restricted_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(id=10, bot=False, roles=[], guild_permissions=discord.Permissions.none()),
        type=discord.InteractionType.component,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
    assert await authorize_guild_user_interaction(interaction=restricted_ix) is False  # type: ignore[arg-type]

    # 2. Caller-denied user is NOT counted in ui.component.invoked or DAU
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    denied_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(id=20, bot=False, roles=[], guild_permissions=discord.Permissions.none()),
        type=discord.InteractionType.component,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    assert await authorize_caller_interaction(interaction=denied_ix, author_id=10) is False  # type: ignore[arg-type]

    # 3. Revoked admin is NOT counted in ui.component.invoked or DAU
    revoked_admin_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(id=30, bot=False, roles=[], guild_permissions=discord.Permissions.none()),
        type=discord.InteractionType.component,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_admin_server_config(interaction=revoked_admin_ix, author_id=30) is None  # type: ignore[arg-type]

    # 4. Authorized modal interaction checked twice (interaction_check + on_submit) is recorded once
    modal_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(id=40, bot=False, roles=[], guild_permissions=discord.Permissions.none()),
        type=discord.InteractionType.modal_submit,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    assert await authorize_guild_user_interaction(interaction=modal_ix) is True  # type: ignore[arg-type]
    assert await authorize_guild_user_interaction(interaction=modal_ix) is True  # type: ignore[arg-type]

    # 5. Authorized admin component interaction uses returned ServerConfig for ADMIN classification
    admin_cfg = make_server_config(server_id=111, admin_role_ids=[999])
    admin_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(
            id=50,
            bot=False,
            roles=[SimpleNamespace(id=999)],
            guild_permissions=discord.Permissions.none(),
        ),
        type=discord.InteractionType.component,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(return_value=admin_cfg))
    assert await authorize_admin_server_config(interaction=admin_ix, author_id=50) is admin_cfg  # type: ignore[arg-type]

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, actors, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[(MetricName.UI_INTERACTION_RESTRICTED, MetricUserType.REGULAR)] == 1
    assert counter_map[(MetricName.UI_INTERACTION_CALLER_DENIED, MetricUserType.REGULAR)] == 1
    assert counter_map[(MetricName.UI_MODAL_SUBMITTED, MetricUserType.REGULAR)] == 1
    assert counter_map[(MetricName.UI_COMPONENT_INVOKED, MetricUserType.ADMIN)] == 1
    assert {a.user_id for a in actors} == {40, 50}


def test_build_default_channel_and_role_values() -> None:
    assert common_views.build_default_channel_values(channel_id=None) == []
    channel_defaults = common_views.build_default_channel_values(channel_id=777)
    assert len(channel_defaults) == 1
    assert channel_defaults[0].id == 777
    assert channel_defaults[0].type is discord.SelectDefaultValueType.channel

    guild = MagicMock(spec=discord.Guild)
    guild.get_role = MagicMock(side_effect=lambda rid: SimpleNamespace(id=rid) if rid in {100, 200, 300} else None)
    role_defaults = common_views.build_default_role_values(
        role_ids=[True, "bad", "999", 100, "200", 300],
        guild=guild,
        limit=2,
    )
    assert [item.id for item in role_defaults] == [100, 200]
    assert all(item.type is discord.SelectDefaultValueType.role for item in role_defaults)
    assert [item.id for item in common_views.build_default_role_values(role_ids=["999", 100], guild=None)] == [999, 100]


def test_shared_user_display_pagination_and_card_helpers() -> None:
    assert require_positive_int(value=5, name="page_size") == 5
    bad_positive_ints: tuple[Any, ...] = (0, -1, True, "5", 5.5, float("nan"), None)
    for bad in bad_positive_ints:
        with pytest.raises(ValueError, match="page_size must be positive"):
            require_positive_int(value=bad, name="page_size")

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_user_display_name(user_id=100, max_length=0)
    with pytest.raises(ValueError, match="max_length must be positive"):
        format_user_display_name(user_id=100, max_length=True)

    assert format_user_display_name(user_id=100, display_name="Alice") == "Alice"
    assert format_user_display_name(user_id=100, display_name="   ") == "User 100"
    assert format_user_display_name(user_id=100, display_name="A" * 25) == f"{'A' * 15}…"
    assert format_user_display_name(user_id=100, display_name="Alice", max_length=1) == "…"
    assert len(format_user_display_name(user_id=100, display_name="*" * 30)) <= MAX_USER_DISPLAY_NAME_LENGTH
    assert format_user_profile_link(user_id=100, display_name="Alice") == "[Alice](https://discord.com/users/100)"
    assert (
        format_user_profile_link(user_id=100, display_name="Alice", suppress_embeds=True)
        == "[Alice](<https://discord.com/users/100>)"
    )

    assert (
        format_pagination_footer(page=1, total_pages=3, total_count=45, singular="character", plural="characters")
        == "-# Page 2 of 3 • 45 characters"
    )
    assert (
        format_pagination_footer(page=0, total_pages=1, total_count=1, singular="character", plural="characters")
        == "-# 1 character"
    )

    items_no_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="No items",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
    )
    assert len(items_no_footer) == 3

    items_with_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="No items",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
        show_footer_when_empty=True,
    )
    assert len(items_with_footer) == 4
    assert "\u2014" not in items_with_footer[3].content  # type: ignore[attr-defined]

    action_row = discord.ui.ActionRow(discord.ui.Button(label="Prev"))
    items_with_row = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        action_row=action_row,
    )
    assert len(items_with_row) == 6
    assert isinstance(items_with_row[4], discord.ui.Separator)
    assert items_with_row[5] is action_row

    select_row = discord.ui.ActionRow(discord.ui.Select(options=[discord.SelectOption(label="A", value="a")]))
    button_row = discord.ui.ActionRow(discord.ui.Button(label="Next"))
    items_with_rows = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        action_rows=(select_row, button_row),
    )
    assert len(items_with_rows) == 7
    assert isinstance(items_with_rows[4], discord.ui.Separator)
    assert items_with_rows[5] is select_row
    assert items_with_rows[6] is button_row

    with pytest.raises(ValueError, match="Cannot specify both action_row and action_rows"):
        build_paginated_card_items(
            header_text="## Header",
            body_text="Body",
            page=0,
            total_pages=2,
            total_count=20,
            singular="item",
            plural="items",
            action_row=action_row,
            action_rows=(select_row,),
        )

    items_extra_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        extra_footer_lines=("   ", "  -# Source: [ClassicRank](https://classicrank.com)  "),
    )
    assert len(items_extra_footer) == 4
    assert items_extra_footer[3].content == (  # type: ignore[attr-defined]
        "-# Page 1 of 2 • 20 items\n-# Source: [ClassicRank](https://classicrank.com)"
    )

    items_empty_with_extra_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="Empty",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
        show_footer_when_empty=False,
        extra_footer_lines=("-# Extra line",),
    )
    assert len(items_empty_with_extra_footer) == 4
    assert items_empty_with_extra_footer[3].content == "-# Extra line"  # type: ignore[attr-defined]

    for bad_extra in ("-# single string", b"-# bytes"):
        with pytest.raises(ValueError, match="extra_footer_lines"):
            build_paginated_card_items(
                header_text="## Header",
                body_text="Body",
                page=0,
                total_pages=1,
                total_count=1,
                singular="item",
                plural="items",
                extra_footer_lines=bad_extra,  # type: ignore[arg-type]
            )

    assert format_select_option_text(text="  Hello\n  World  ", fallback="Default") == "Hello World"
    assert format_select_option_text(text="   \u200b  ", fallback="  Fallback Label  ") == "Fallback Label"
    assert format_select_option_text(text="A" * 120, fallback="Fallback") == ("A" * 99) + "…"
    assert format_select_option_text(text="Long", fallback="Fallback", max_length=1) == "…"
    for bad_max_len in (0, -1, True):
        with pytest.raises(ValueError, match="max_length must be positive"):
            format_select_option_text(
                text="Hello",
                fallback="Fallback",
                max_length=bad_max_len,
            )


def test_build_user_allowed_mentions() -> None:
    empty_mentions = build_user_allowed_mentions(user_ids=())
    assert empty_mentions.users is False
    assert empty_mentions.roles is False
    assert empty_mentions.everyone is False
    assert empty_mentions.replied_user is False

    deduped = build_user_allowed_mentions(user_ids=(202, 101, 202, 303))
    assert deduped.roles is False
    assert deduped.everyone is False
    assert deduped.replied_user is False
    assert isinstance(deduped.users, list)
    assert [obj.id for obj in deduped.users] == [202, 101, 303]

    capped = build_user_allowed_mentions(user_ids=tuple(range(1, 150)))
    assert isinstance(capped.users, list)
    assert len(capped.users) == MAX_DISCORD_ALLOWED_USER_MENTIONS
    assert [obj.id for obj in capped.users[:3]] == [1, 2, 3]
    assert capped.users[-1].id == MAX_DISCORD_ALLOWED_USER_MENTIONS

    custom_capped = build_user_allowed_mentions(user_ids=(101, 202, 303), max_mentions=2)
    assert isinstance(custom_capped.users, list)
    assert [obj.id for obj in custom_capped.users] == [101, 202]

    for bad_max in (0, -1, True):
        with pytest.raises(ValueError, match="max_mentions must be positive"):
            build_user_allowed_mentions(user_ids=(101,), max_mentions=bad_max)

    with pytest.raises(ValueError, match="cannot exceed"):
        build_user_allowed_mentions(user_ids=(101,), max_mentions=MAX_DISCORD_ALLOWED_USER_MENTIONS + 1)


def test_format_validation_error_messages() -> None:
    assert format_validation_error_messages(errors=("one",), format_error=lambda e: f"err:{e}") == "err:one"
    assert (
        format_validation_error_messages(errors=("one", "two"), format_error=lambda e: f"err:{e}")
        == "Please fix the following issues:\n• err:one\n• err:two"
    )
    with pytest.raises(ValueError, match="at least one CustomError"):
        format_validation_error_messages(errors=(), format_error=str, error_label="CustomError")


async def test_send_modal_validation_error_notice(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    notice_mock = AsyncMock()
    monkeypatch.setattr(common_views, "send_deferred_ephemeral_notice", notice_mock)
    ix = _make_interaction(guild_id=42, user_id=10)
    val_err = ValidationError.from_exception_data("test_modal", [])

    # Single mapped error.
    await send_modal_validation_error_notice(
        interaction=ix,  # type: ignore[arg-type]
        modal_name="DemoModal",
        error=val_err,
        map_error=lambda _e: ("bad_name",),
        format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=lambda x: f"Fix {x}"),
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )
    notice_mock.assert_awaited_once_with(
        interaction=ix,
        message="Fix bad_name",
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )

    # Multiple mapped errors.
    notice_mock.reset_mock()
    await send_modal_validation_error_notice(
        interaction=ix,  # type: ignore[arg-type]
        modal_name="DemoModal",
        error=val_err,
        map_error=lambda _e: ("bad_name", "bad_alias"),
        format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=lambda x: f"Fix {x}"),
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )
    notice_mock.assert_awaited_once_with(
        interaction=ix,
        message="Please fix the following issues:\n• Fix bad_name\n• Fix bad_alias",
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )

    # Unmapped / empty mapped result logs ERROR and falls back to GENERIC_ERROR.
    for empty_result in (None, ()):
        notice_mock.reset_mock()
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="views.common"):
            await send_modal_validation_error_notice(
                interaction=ix,  # type: ignore[arg-type]
                modal_name="DemoModal",
                error=val_err,
                map_error=lambda _e, res=empty_result: res,
                format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=str),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
        notice_mock.assert_awaited_once_with(
            interaction=ix,
            message=GENERIC_ERROR,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        assert any(
            rec.levelno == logging.ERROR and "Unexpected validation error submitting modal DemoModal" in rec.message
            for rec in caplog.records
        )


async def test_authorize_applicant_and_defer_helpers_bypass_blocklist_and_enforce_timeout_and_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)
    mock_full_restriction = AsyncMock(return_value=BlockedRoleRestriction())
    monkeypatch.setattr(common_views, "check_user_restriction", mock_full_restriction)

    # DM and wrong-applicant checks fail synchronously before any defer or timeout lookup.
    dm_ix = _make_interaction(guild_id=None, user_id=10)
    assert await defer_and_authorize_applicant_interaction(interaction=dm_ix, applicant_user_id=10) is False  # type: ignore[arg-type]
    dm_ix.response.defer.assert_not_awaited()

    wrong_ix = _make_interaction(guild_id=1, user_id=99)
    wrong_ix.type = discord.InteractionType.component
    wrong_ix.extras = {}
    assert await defer_and_authorize_applicant_interaction(interaction=wrong_ix, applicant_user_id=10) is False  # type: ignore[arg-type]
    wrong_ix.response.defer.assert_not_awaited()

    # Lookup error returns GENERIC_ERROR.
    monkeypatch.setattr(common_views, "check_user_timeout_only", AsyncMock(side_effect=TimeoutLookupError("down")))
    err_ix = _make_interaction(guild_id=1, user_id=10)
    assert await authorize_applicant_interaction(interaction=err_ix, applicant_user_id=10) is False  # type: ignore[arg-type]

    # Active timeout blocks applicant and records UI_INTERACTION_RESTRICTED.
    expires_at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_timeout_only",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    to_ix = _make_interaction(guild_id=1, user_id=10)
    to_ix.type = discord.InteractionType.component
    to_ix.extras = {}
    assert await authorize_applicant_interaction(interaction=to_ix, applicant_user_id=10) is False  # type: ignore[arg-type]

    # Undeferred applicant check omits timeout= kwarg and succeeds with UI modal metric.
    undeferred_check = AsyncMock(return_value=None)
    monkeypatch.setattr(common_views, "check_user_timeout_only", undeferred_check)
    ok_ix = _make_interaction(guild_id=1, user_id=10)
    ok_ix.type = discord.InteractionType.modal_submit
    ok_ix.extras = {}
    assert await authorize_applicant_interaction(interaction=ok_ix, applicant_user_id=10) is True  # type: ignore[arg-type]
    assert undeferred_check.await_args is not None
    assert "timeout" not in undeferred_check.await_args.kwargs

    # Deferred check with applicant_user_id=None allows any guild user, defers first, and uses cold-start timeout.
    events: list[str] = []

    async def recording_check(**kwargs: object) -> None:
        events.append("check")
        assert kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    deferred_ix = _make_interaction(guild_id=1, user_id=777)
    deferred_ix.type = discord.InteractionType.component
    deferred_ix.extras = {}
    orig_defer = deferred_ix.response.defer

    async def recording_defer(*args: object, **kwargs: object) -> None:
        events.append("defer")
        await orig_defer(*args, **kwargs)

    deferred_ix.response.defer = AsyncMock(side_effect=recording_defer)
    monkeypatch.setattr(common_views, "check_user_timeout_only", AsyncMock(side_effect=recording_check))
    assert (
        await defer_and_authorize_applicant_interaction(
            interaction=deferred_ix,  # type: ignore[arg-type]
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is True
    )
    assert events == ["defer", "check"]
    orig_defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    # Already-deferred wrong-caller routes notice via edit_original_response without double deferring.
    done_wrong_ix = _make_interaction(guild_id=1, user_id=99)
    done_wrong_ix.response.is_done.return_value = True
    assert (
        await defer_and_authorize_applicant_interaction(
            interaction=done_wrong_ix,  # type: ignore[arg-type]
            applicant_user_id=10,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is False
    )
    done_wrong_ix.response.defer.assert_not_awaited()
    assert done_wrong_ix.edit_original_response.await_args.kwargs["content"] == CALLER_ONLY_APPLICANT_CONTROL_ERROR

    mock_full_restriction.assert_not_awaited()
    assert notices == [
        GUILD_ONLY_ERROR,
        CALLER_ONLY_APPLICANT_CONTROL_ERROR,
        GENERIC_ERROR,
        format_timeout_notice(expires_at=expires_at),
    ]

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, actors, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[(MetricName.UI_INTERACTION_CALLER_DENIED, MetricUserType.UNKNOWN)] == 2
    assert counter_map[(MetricName.UI_INTERACTION_RESTRICTED, MetricUserType.UNKNOWN)] == 1
    assert counter_map[(MetricName.UI_MODAL_SUBMITTED, MetricUserType.UNKNOWN)] == 1
    assert counter_map[(MetricName.UI_COMPONENT_INVOKED, MetricUserType.UNKNOWN)] == 1
    assert {a.user_id for a in actors} == {10, 777}


async def test_shared_admin_authorization_helpers_allow_any_unrestricted_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)

    # DM rejected without defer.
    dm_ix = _make_interaction(guild_id=None, user_id=50)
    assert await defer_and_authorize_shared_admin_server_config(interaction=dm_ix) is None  # type: ignore[arg-type]
    dm_ix.response.defer.assert_not_awaited()

    # Restricted user (blocked role) rejected before admin lookup.
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
    mock_admin = AsyncMock()
    monkeypatch.setattr(common_views, "authorize_server_admin", mock_admin)
    blocked_ix = _make_interaction(guild_id=123, user_id=50)
    assert await authorize_shared_admin_interaction(interaction=blocked_ix) is False  # type: ignore[arg-type]
    mock_admin.assert_not_awaited()

    # Non-admin, DB error, and unexpected error return appropriate notices.
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    admin_ix = _make_interaction(guild_id=123, user_id=50)

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_shared_admin_server_config(interaction=admin_ix) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=DatabaseUnavailableError("down")))
    assert await authorize_shared_admin_server_config(interaction=admin_ix) is None  # type: ignore[arg-type]

    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(side_effect=RuntimeError("corrupt")))
    assert await authorize_shared_admin_server_config(interaction=admin_ix) is None  # type: ignore[arg-type]

    # Defer-then-authorize works for any admin user ID with cold-start timeout and records ADMIN metrics.
    admin_cfg = make_server_config(server_id=123, admin_role_ids=[999])
    events: list[str] = []

    async def recording_check(**kwargs: object) -> None:
        events.append("check")
        assert kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    ok_ix = _make_interaction(guild_id=123, user_id=888)
    ok_ix.user = SimpleNamespace(
        id=888,
        bot=False,
        roles=[SimpleNamespace(id=999)],
        guild_permissions=discord.Permissions.none(),
    )
    ok_ix.type = discord.InteractionType.component
    ok_ix.extras = {}
    orig_defer = ok_ix.response.defer

    async def recording_defer(*args: object, **kwargs: object) -> None:
        events.append("defer")
        await orig_defer(*args, **kwargs)

    ok_ix.response.defer = AsyncMock(side_effect=recording_defer)
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=recording_check))
    monkeypatch.setattr(common_views, "authorize_server_admin", AsyncMock(return_value=admin_cfg))

    assert (
        await defer_and_authorize_shared_admin_interaction(
            interaction=ok_ix,  # type: ignore[arg-type]
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        is True
    )
    assert events == ["defer", "check"]
    orig_defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    assert notices == [
        GUILD_ONLY_ERROR,
        BOT_ACCESS_DENIED_ERROR,
        ADMIN_PERMISSION_ERROR,
        GENERIC_ERROR,
        SERVER_CONFIG_LOAD_ERROR,
    ]

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, actors, _ = flush_mock.await_args.args
    counter_map = {(c.metric_key, c.user_type): c.delta for c in counters}
    assert counter_map[(MetricName.UI_COMPONENT_INVOKED, MetricUserType.ADMIN)] == 1
    assert {a.user_id for a in actors} == {888}


async def test_edit_view_and_safe_edit_layout_view_support_optional_attachments() -> None:
    view = discord.ui.LayoutView()
    sample_file = MagicMock(spec=discord.File)

    # 1. edit_view_from_interaction omits attachments when None and forwards them when specified.
    open_ix = _make_interaction()
    open_ix.response.edit_message = AsyncMock()
    await edit_view_from_interaction(interaction=open_ix, view=view)  # type: ignore[arg-type]
    assert open_ix.response.edit_message.await_count == 1
    assert open_ix.response.edit_message.await_args is not None
    assert set(open_ix.response.edit_message.await_args.kwargs) == {"view", "allowed_mentions"}
    assert open_ix.response.edit_message.await_args.kwargs["view"] is view
    assert open_ix.response.edit_message.await_args.kwargs["allowed_mentions"].users is False

    open_ix.response.edit_message.reset_mock()
    await edit_view_from_interaction(interaction=open_ix, view=view, attachments=[])  # type: ignore[arg-type]
    assert open_ix.response.edit_message.await_count == 1
    assert open_ix.response.edit_message.await_args is not None
    assert set(open_ix.response.edit_message.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert open_ix.response.edit_message.await_args.kwargs["view"] is view
    assert open_ix.response.edit_message.await_args.kwargs["attachments"] == []
    assert open_ix.response.edit_message.await_args.kwargs["allowed_mentions"].users is False

    done_ix = _make_interaction()
    done_ix.response.is_done.return_value = True
    await edit_view_from_interaction(interaction=done_ix, view=view)  # type: ignore[arg-type]
    assert done_ix.edit_original_response.await_count == 1
    assert set(done_ix.edit_original_response.await_args.kwargs) == {"view", "allowed_mentions"}
    assert done_ix.edit_original_response.await_args.kwargs["view"] is view

    done_ix.edit_original_response.reset_mock()
    await edit_view_from_interaction(interaction=done_ix, view=view, attachments=[sample_file])  # type: ignore[arg-type]
    assert done_ix.edit_original_response.await_count == 1
    assert set(done_ix.edit_original_response.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert done_ix.edit_original_response.await_args.kwargs["attachments"] == [sample_file]

    # 2. safe_edit_layout_view omits attachments when None, forwards when provided, and ignores HTTP errors.
    msg = MagicMock(spec=discord.Message)
    msg.id = 555
    msg.edit = AsyncMock()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
    )
    assert msg.edit.await_count == 1
    assert set(msg.edit.await_args.kwargs) == {"view", "allowed_mentions"}
    assert msg.edit.await_args.kwargs["view"] is view

    msg.edit.reset_mock()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
        attachments=[],
    )
    assert msg.edit.await_count == 1
    assert set(msg.edit.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert msg.edit.await_args.kwargs["attachments"] == []

    msg.edit = AsyncMock(
        side_effect=discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="Gone")
    )
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
        attachments=[],
    )

    eph_ix = _make_interaction()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=eph_ix,  # type: ignore[arg-type]
        context_label="test",
        attachments=[],
    )
    assert eph_ix.edit_original_response.await_count == 1
    assert set(eph_ix.edit_original_response.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert eph_ix.edit_original_response.await_args.kwargs["attachments"] == []

    eph_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(response=MagicMock(status=500, reason="Error"), message="Boom")
    )
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=eph_ix,  # type: ignore[arg-type]
        context_label="test",
        attachments=[sample_file],
    )

    # Ephemeral edit with no interaction is a no-op.
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=None,
        context_label="test",
        attachments=[],
    )
