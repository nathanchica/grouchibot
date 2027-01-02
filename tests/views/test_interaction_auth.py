from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from domain.errors import AdminPermissionError
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
    UserRestriction,
)
from services.errors import RestrictionVerificationError, ServerConfigLookupError, TimeoutLookupError
from tests.factories import make_server_config
from utils import interactions as utils_interactions
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    BOT_ACCESS_DENIED_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
    SERVER_CONFIG_LOAD_ERROR,
)
from utils.interactions import DeferredNoticeMode
from utils.metrics import MetricsCollector, set_metrics_collector
from views import interaction_auth
from views.formatting import format_timeout_notice
from views.interaction_auth import (
    CALLER_ONLY_APPLICANT_CONTROL_ERROR,
    CALLER_ONLY_CONTROL_ERROR,
    authorize_admin_interaction,
    authorize_admin_server_config,
    authorize_applicant_interaction,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    authorize_shared_admin_interaction,
    authorize_shared_admin_server_config,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_admin_server_config,
    defer_and_authorize_applicant_interaction,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
    defer_and_authorize_shared_admin_interaction,
    defer_and_authorize_shared_admin_server_config,
    precheck_interaction_guild_caller,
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

    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        interaction_auth, "check_user_restriction", AsyncMock(side_effect=ServerConfigLookupError("cfg err"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        interaction_auth, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    assert not await authorize_caller_interaction(
        interaction=_make_interaction(guild_id=1, user_id=10),  # type: ignore[arg-type]
        author_id=10,
    )

    monkeypatch.setattr(
        interaction_auth,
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

    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=TimeoutLookupError("db err")))
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(
        interaction_auth, "check_user_restriction", AsyncMock(side_effect=RestrictionVerificationError("fetch failed"))
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    assert not await authorize_guild_user_interaction(
        interaction=_make_interaction(guild_id=1, user_id=42),  # type: ignore[arg-type]
    )

    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", mock_deferred_check)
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", mock_ephemeral_check)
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", mock_undeferred_check)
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

    wrong_user_config = await authorize_admin_server_config(
        interaction=_make_interaction(guild_id=123, user_id=99),  # type: ignore[arg-type]
        author_id=10,
    )
    assert wrong_user_config is None

    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    monkeypatch.setattr(
        interaction_auth, "authorize_server_admin", AsyncMock(side_effect=DatabaseUnavailableError("down"))
    )
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=RuntimeError("corrupt")))
    assert await authorize_admin_server_config(interaction=interaction, author_id=10) is None  # type: ignore[arg-type]

    assert notices == [
        CALLER_ONLY_CONTROL_ERROR,
        ADMIN_PERMISSION_ERROR,
        GENERIC_ERROR,
        SERVER_CONFIG_LOAD_ERROR,
    ]

    expected_config = make_server_config(server_id=123)
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(return_value=expected_config))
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=fake_check_restriction))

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
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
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
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(return_value=expected_config))
    assert (
        await defer_and_authorize_admin_server_config(
            interaction=admin_ok_ix,  # type: ignore[arg-type]
            author_id=10,
            deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
        )
        is expected_config
    )
    admin_ok_ix.response.defer.assert_awaited_once_with(thinking=True)


async def test_ui_interaction_metrics_and_dau_recorded_post_authorization_and_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(interaction_auth, "send_deferred_ephemeral_notice", AsyncMock())

    # 1. Restricted user is NOT counted in ui.component.invoked or DAU
    restricted_ix = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        user=SimpleNamespace(id=10, bot=False, roles=[], guild_permissions=discord.Permissions.none()),
        type=discord.InteractionType.component,
        extras={},
        response=SimpleNamespace(is_done=MagicMock(return_value=False), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
    assert await authorize_guild_user_interaction(interaction=restricted_ix) is False  # type: ignore[arg-type]

    # 2. Caller-denied user is NOT counted in ui.component.invoked or DAU
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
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
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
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
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(return_value=admin_cfg))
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


async def test_authorize_applicant_and_defer_helpers_bypass_blocklist_and_enforce_timeout_and_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    notices: list[str] = []

    async def fake_send_notice(*, interaction: object, message: str) -> None:
        notices.append(message)

    monkeypatch.setattr(utils_interactions, "send_ephemeral_notice", fake_send_notice)
    mock_full_restriction = AsyncMock(return_value=BlockedRoleRestriction())
    monkeypatch.setattr(interaction_auth, "check_user_restriction", mock_full_restriction)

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
    monkeypatch.setattr(interaction_auth, "check_user_timeout_only", AsyncMock(side_effect=TimeoutLookupError("down")))
    err_ix = _make_interaction(guild_id=1, user_id=10)
    assert await authorize_applicant_interaction(interaction=err_ix, applicant_user_id=10) is False  # type: ignore[arg-type]

    # Active timeout blocks applicant and records UI_INTERACTION_RESTRICTED.
    expires_at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        interaction_auth,
        "check_user_timeout_only",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    to_ix = _make_interaction(guild_id=1, user_id=10)
    to_ix.type = discord.InteractionType.component
    to_ix.extras = {}
    assert await authorize_applicant_interaction(interaction=to_ix, applicant_user_id=10) is False  # type: ignore[arg-type]

    # Undeferred applicant check omits timeout= kwarg and succeeds with UI modal metric.
    undeferred_check = AsyncMock(return_value=None)
    monkeypatch.setattr(interaction_auth, "check_user_timeout_only", undeferred_check)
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
    monkeypatch.setattr(interaction_auth, "check_user_timeout_only", AsyncMock(side_effect=recording_check))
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction()))
    mock_admin = AsyncMock()
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", mock_admin)
    blocked_ix = _make_interaction(guild_id=123, user_id=50)
    assert await authorize_shared_admin_interaction(interaction=blocked_ix) is False  # type: ignore[arg-type]
    mock_admin.assert_not_awaited()

    # Non-admin, DB error, and unexpected error return appropriate notices.
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    admin_ix = _make_interaction(guild_id=123, user_id=50)

    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    assert await authorize_shared_admin_server_config(interaction=admin_ix) is None  # type: ignore[arg-type]

    monkeypatch.setattr(
        interaction_auth, "authorize_server_admin", AsyncMock(side_effect=DatabaseUnavailableError("down"))
    )
    assert await authorize_shared_admin_server_config(interaction=admin_ix) is None  # type: ignore[arg-type]

    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(side_effect=RuntimeError("corrupt")))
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
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=recording_check))
    monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(return_value=admin_cfg))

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
