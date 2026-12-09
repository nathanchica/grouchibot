from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from data.user_settings.models import UserSettings
from services.common import UserRestriction
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from services.user_settings.errors import UserSettingsError
from services.user_settings.types import UpdateTimezoneResult
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.timezone import TimezoneErrorCode, get_timezone_info
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, format_timeout_notice
from views.user_settings import modals as modals_module
from views.user_settings.modals import SetTimezoneModal


def _make_interaction(*, guild_id: int | None = 1, user_id: int = 100) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = SimpleNamespace(id=user_id, display_name="Alice")
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        client=SimpleNamespace(),
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


async def test_set_timezone_modal_layout_limits_and_auth_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    modal = SetTimezoneModal(current_timezone="America/Los_Angeles", author_id=100)
    assert len(modal.title) <= 45
    assert modal.timezone_input.default == "America/Los_Angeles"
    assert modal.timezone_input.required is False
    assert len(modal.timezone_input.placeholder or "") <= 100
    assert len(modal.timezone_label.description or "") <= 100

    update_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "update_user_timezone_from_input", update_mock)

    # Active timeout blocks both interaction_check and direct on_submit.
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.timeout(expires_at=expires_at)),
    )
    timed_out_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(timed_out_ix) is False  # type: ignore[arg-type]
    timed_out_ix.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    direct_ix = _make_interaction(guild_id=1, user_id=100)
    await modal.on_submit(direct_ix)  # type: ignore[arg-type]
    update_mock.assert_not_awaited()
    direct_ix.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Blocked role rejected.
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction.blocked_role()),
    )
    blocked_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(blocked_ix) is False  # type: ignore[arg-type]
    blocked_ix.response.send_message.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

    # DM rejected.
    dm_ix = _make_interaction(guild_id=None, user_id=100)
    await modal.on_submit(dm_ix)  # type: ignore[arg-type]
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Non-caller rejected.
    wrong_caller_ix = _make_interaction(guild_id=1, user_id=999)
    assert await modal.interaction_check(wrong_caller_ix) is False  # type: ignore[arg-type]
    wrong_caller_ix.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)

    # Valid submission deduplicates restriction lookup between interaction_check and on_submit.
    clear_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(common_views, "check_user_restriction", clear_lookup)
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="Asia/Tokyo", now=t0)
    result = UpdateTimezoneResult(
        settings=UserSettings(user_id=100, timezone="Asia/Tokyo"),
        previous_timezone="America/Los_Angeles",
        timezone_info=tz_info,
        changed=True,
    )
    update_mock.return_value = result
    modal.timezone_input._value = "Tokyo"

    valid_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(valid_ix) is True  # type: ignore[arg-type]
    await modal.on_submit(valid_ix)  # type: ignore[arg-type]
    assert clear_lookup.await_count == 1
    update_mock.assert_awaited_once_with(
        user=valid_ix.user,
        raw_timezone="Tokyo",
        ctx=GuildContext(guild_id=1, guild=valid_ix.guild, bot=valid_ix.client),
    )
    valid_ix.response.send_message.assert_awaited_once()
    assert "Updated your timezone to `Asia/Tokyo`" in valid_ix.response.send_message.call_args.args[0]
    assert valid_ix.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_set_timezone_modal_callbacks_clearing_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))

    # 1. Blank input clears timezone and invokes on_success callback.
    on_success = AsyncMock()
    clear_modal = SetTimezoneModal(current_timezone="UTC", author_id=100, on_success=on_success)
    clear_modal.timezone_input._value = "   "
    cleared_result = UpdateTimezoneResult(
        settings=UserSettings(user_id=100, timezone=None),
        previous_timezone="UTC",
        timezone_info=None,
        changed=True,
    )
    update_mock = AsyncMock(return_value=cleared_result)
    monkeypatch.setattr(modals_module, "update_user_timezone_from_input", update_mock)

    clear_ix = _make_interaction(guild_id=1, user_id=100)
    await clear_modal.on_submit(clear_ix)  # type: ignore[arg-type]
    update_mock.assert_awaited_once_with(
        user=clear_ix.user,
        raw_timezone="   ",
        ctx=GuildContext(guild_id=1, guild=clear_ix.guild, bot=clear_ix.client),
    )
    on_success.assert_awaited_once_with(clear_ix, cleared_result)
    clear_ix.response.send_message.assert_not_awaited()

    # 2. UserSettingsError sends formatted ephemeral error notice.
    err_modal = SetTimezoneModal(author_id=100)
    err_modal.timezone_input._value = "CST"
    monkeypatch.setattr(
        modals_module,
        "update_user_timezone_from_input",
        AsyncMock(
            side_effect=UserSettingsError.timezone(
                code=TimezoneErrorCode.AMBIGUOUS,
                raw_value="CST",
                suggestions=("America/Chicago", "Asia/Shanghai"),
            )
        ),
    )
    err_ix = _make_interaction(guild_id=1, user_id=100)
    await err_modal.on_submit(err_ix)  # type: ignore[arg-type]
    err_ix.response.send_message.assert_awaited_once()
    msg = err_ix.response.send_message.call_args.args[0]
    assert "ambiguous" in msg
    assert "`America/Chicago`, `Asia/Shanghai`" in msg
    assert err_ix.response.send_message.call_args.kwargs["ephemeral"] is True

    # 3. DB/unexpected exception sends sanitized GENERIC_ERROR notice.
    monkeypatch.setattr(
        modals_module,
        "update_user_timezone_from_input",
        AsyncMock(side_effect=DatabaseUnavailableError("pg down")),
    )
    db_ix = _make_interaction(guild_id=1, user_id=100)
    await err_modal.on_submit(db_ix)  # type: ignore[arg-type]
    db_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # 4. Post-commit callback failure falls back to confirmation + refresh notice.
    t0 = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    ok_result = UpdateTimezoneResult(
        settings=UserSettings(user_id=100, timezone="UTC"),
        previous_timezone=None,
        timezone_info=get_timezone_info(iana="UTC", now=t0),
        changed=True,
    )
    monkeypatch.setattr(
        modals_module,
        "update_user_timezone_from_input",
        AsyncMock(return_value=ok_result),
    )
    failing_callback = AsyncMock(side_effect=RuntimeError("discord edit failed"))
    cb_fail_modal = SetTimezoneModal(on_success=failing_callback)
    cb_fail_modal.timezone_input._value = "UTC"

    cb_fail_ix = _make_interaction(guild_id=1, user_id=100)
    await cb_fail_modal.on_submit(cb_fail_ix)  # type: ignore[arg-type]
    cb_fail_ix.response.send_message.assert_awaited_once()
    fallback_msg = cb_fail_ix.response.send_message.call_args.args[0]
    assert "Updated your timezone to `UTC`" in fallback_msg
    assert "run `/settings view`" in fallback_msg
    assert cb_fail_ix.response.send_message.call_args.kwargs["ephemeral"] is True
