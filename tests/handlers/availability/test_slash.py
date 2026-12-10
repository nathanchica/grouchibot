from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
)
from data.config.constants import EmbedColor
from data.metrics.constants import MetricOutcome
from handlers.availability.slash import (
    handle_slash_availability_clear,
    handle_slash_availability_edit,
    handle_slash_availability_special_add,
    handle_slash_availability_special_edit,
    handle_slash_availability_view,
)
from handlers.common import get_command_metric_outcome
from services.availability.errors import AvailabilityError
from services.availability.types import (
    AvailabilityClearScope,
    AvailabilityOverrideMode,
    EffectiveAvailabilityView,
    LocalAvailabilityWindow,
    ProjectedDisplayDay,
    ProjectedDisplayWindow,
    SpecialOverrideDateFeedback,
    UpsertSpecialAvailabilityResult,
    UserAvailabilityState,
)
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.timezone import get_timezone_info
from views.availability.availability_view import AvailabilityView
from views.availability.clear_view import AvailabilityClearConfirmView
from views.availability.formatting import (
    format_availability_cleared_message,
    format_availability_error_message,
)
from views.availability.modals import SpecialAvailabilityModal, WeeklyAvailabilityModal
from views.availability.special_feedback_view import SpecialOverrideFeedbackView


def _make_interaction(
    *,
    guild_id: int | None = 111,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = None
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        interaction.guild = guild
        interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = actor_id
    user.display_name = "Alice"
    user.display_avatar = MagicMock()
    user.display_avatar.url = f"https://cdn.example/{actor_id}.png"
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)

    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return interaction


def _assert_allowed_mentions_none(mock_call: AsyncMock) -> dict[str, object]:
    kwargs = mock_call.await_args.kwargs
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return kwargs


def _make_effective_view(
    *,
    is_self: bool = True,
    forced_utc: bool = False,
    target_has_availability: bool = True,
) -> EffectiveAvailabilityView:
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="UTC" if forced_utc else "America/Los_Angeles", now=now)
    return EffectiveAvailabilityView(
        target_user_id=222 if is_self else 333,
        is_self=is_self,
        target_has_timezone=True,
        target_has_availability=target_has_availability,
        updated_at=now if target_has_availability else None,
        display_timezone=tz_info,
        viewer_has_timezone=not forced_utc,
        effective_days=(
            (
                ProjectedDisplayDay(
                    display_date=date(2026, 12, 10),
                    windows=(ProjectedDisplayWindow(start_minute=1080, end_minute=1380),),
                ),
            )
            if target_has_availability
            else ()
        ),
        forced_utc=forced_utc,
    )


def _make_state(*, with_tz: bool = True, weekly: bool = True, active_ov: bool = False, expired_ov: bool = False):
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", now=now) if with_tz else None
    weekly_windows = (LocalAvailabilityWindow(0, 1080, 1380),) if weekly else ()
    active = (
        (
            AvailabilityOverride(
                date(2026, 12, 18),
                AvailabilityOverrideMode.ADD,
                (OverrideAvailabilityWindow(1080, 1200),),
            ),
        )
        if active_ov
        else ()
    )
    expired = (
        (
            AvailabilityOverride(
                date(2026, 12, 8),
                AvailabilityOverrideMode.REPLACE,
                (),
            ),
        )
        if expired_ov
        else ()
    )
    snapshot = UserAvailabilitySnapshot(user_id=222, overrides=(*expired, *active))
    return UserAvailabilityState(
        user_id=222,
        timezone_info=tz_info,
        snapshot=snapshot,
        weekly_windows=weekly_windows,
        active_overrides=active,
        total_weekly_minutes=300 if weekly else 0,
    )


async def test_handle_slash_availability_view_ephemeral_public_and_errors() -> None:
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_availability_view(interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=dm_ix) is MetricOutcome.REJECTED

    # Private self view shows edit controls.
    self_ix = _make_interaction()
    self_view = _make_effective_view(is_self=True, forced_utc=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=self_view)) as mock_load,
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability_view(interaction=self_ix)

    self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_load.assert_awaited_once_with(
        target_user=self_ix.user,
        viewer_user=self_ix.user,
        force_utc=False,
        use_cache=False,
    )
    card = _assert_allowed_mentions_none(self_ix.edit_original_response)["view"]
    assert isinstance(card, AvailabilityView)
    assert card.is_ephemeral is True
    assert card.edit_weekly_button.disabled is False
    card.stop()

    # Public view for another user posts via followup.send(..., wait=True) in UTC.
    target = MagicMock(spec=discord.Member)
    target.id = 333
    target.display_name = "Bob"
    target.display_avatar = MagicMock()
    target.display_avatar.url = "https://cdn.example/333.png"
    public_ix = _make_interaction()
    pub_msg = MagicMock(spec=discord.Message)
    public_ix.followup.send = AsyncMock(return_value=pub_msg)
    other_view = _make_effective_view(is_self=False, forced_utc=True)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=other_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_slash_availability_view(interaction=public_ix, user=target, public=True)

    public_ix.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_card = _assert_allowed_mentions_none(public_ix.followup.send)["view"]
    assert isinstance(pub_card, AvailabilityView)
    assert pub_card.message is pub_msg
    assert pub_card.is_ephemeral is False
    pub_card.stop()

    # Empty self private view still renders the interactive card with edit buttons.
    empty_self_ix = _make_interaction()
    empty_self_view = _make_effective_view(is_self=True, forced_utc=False, target_has_availability=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_self_view)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability_view(interaction=empty_self_ix)
    empty_self_card = _assert_allowed_mentions_none(empty_self_ix.edit_original_response)["view"]
    assert isinstance(empty_self_card, AvailabilityView)
    empty_self_card.stop()

    # Empty view for another user (ephemeral or public) and empty public self view send plain non-pinging text.
    empty_other_ix = _make_interaction()
    empty_other_view = _make_effective_view(is_self=False, forced_utc=False, target_has_availability=False)
    with (
        patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_other_view)),
        patch("handlers.availability.slash.get_embed_color") as mock_color,
    ):
        await handle_slash_availability_view(interaction=empty_other_ix, user=target)
    mock_color.assert_not_awaited()
    other_kwargs = _assert_allowed_mentions_none(empty_other_ix.edit_original_response)
    assert other_kwargs["content"] == "<@333> hasn't set their availability yet."
    assert "view" not in other_kwargs

    empty_pub_other_ix = _make_interaction()
    empty_pub_other_view = _make_effective_view(is_self=False, forced_utc=True, target_has_availability=False)
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_pub_other_view)):
        await handle_slash_availability_view(interaction=empty_pub_other_ix, user=target, public=True)
    pub_other_kwargs = _assert_allowed_mentions_none(empty_pub_other_ix.followup.send)
    assert empty_pub_other_ix.followup.send.await_args.args == ("<@333> hasn't set their availability yet.",)
    assert "view" not in pub_other_kwargs

    empty_pub_self_ix = _make_interaction()
    empty_pub_self_view = _make_effective_view(is_self=True, forced_utc=True, target_has_availability=False)
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(return_value=empty_pub_self_view)):
        await handle_slash_availability_view(interaction=empty_pub_self_ix, public=True)
    _assert_allowed_mentions_none(empty_pub_self_ix.followup.send)
    assert empty_pub_self_ix.followup.send.await_args.args == ("<@222> hasn't set their availability yet.",)

    # Public error cleans up public deferred placeholder via send_ephemeral_followup_error.
    bot_ix = _make_interaction()
    bot_err = AvailabilityError.bot_target(user=target, action="view")
    with patch("handlers.availability.slash.load_availability_view", new=AsyncMock(side_effect=bot_err)):
        await handle_slash_availability_view(interaction=bot_ix, user=target, public=True)
    bot_ix.delete_original_response.assert_awaited_once()
    assert bot_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert bot_ix.followup.send.await_args.args == (format_availability_error_message(error=bot_err),)
    assert get_command_metric_outcome(target=bot_ix) is MetricOutcome.REJECTED

    # Ephemeral DB error edits deferred original response with GENERIC_ERROR.
    db_ix = _make_interaction()
    with patch(
        "handlers.availability.slash.load_availability_view",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_availability_view(interaction=db_ix)
    assert _assert_allowed_mentions_none(db_ix.edit_original_response)["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR


async def test_handle_slash_availability_edit_and_special_edit_modals() -> None:
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_availability_edit(interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Missing timezone -> TIMEZONE_REQUIRED notice without deferring.
    no_tz_ix = _make_interaction()
    with patch(
        "handlers.availability.slash.load_user_availability",
        new=AsyncMock(return_value=_make_state(with_tz=False, weekly=False)),
    ):
        await handle_slash_availability_edit(interaction=no_tz_ix)
    no_tz_ix.response.defer.assert_not_awaited()
    no_tz_ix.response.send_modal.assert_not_awaited()
    assert "/settings timezone" in no_tz_ix.response.send_message.await_args.args[0]
    assert get_command_metric_outcome(target=no_tz_ix) is MetricOutcome.REJECTED

    # Valid state opens WeeklyAvailabilityModal and SpecialAvailabilityModal.
    weekly_ix = _make_interaction()
    state = _make_state(with_tz=True, weekly=True, active_ov=True)
    with patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=state)):
        await handle_slash_availability_edit(interaction=weekly_ix)
    assert isinstance(weekly_ix.response.send_modal.await_args.args[0], WeeklyAvailabilityModal)

    special_ix = _make_interaction()
    with patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=state)):
        await handle_slash_availability_special_edit(interaction=special_ix)
    assert isinstance(special_ix.response.send_modal.await_args.args[0], SpecialAvailabilityModal)

    # Unexpected error sends GENERIC_ERROR.
    err_ix = _make_interaction()
    with patch(
        "handlers.availability.slash.load_user_availability",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_availability_special_edit(interaction=err_ix)
    err_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.DB_ERROR


async def test_handle_slash_availability_special_add_feedback_and_errors() -> None:
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_availability_special_add(interaction=dm_ix, schedule="Dec 18 6-8pm")
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    tz_info = get_timezone_info(iana="America/Los_Angeles", now=now)
    ov = AvailabilityOverride(
        date(2026, 12, 18),
        AvailabilityOverrideMode.ADD,
        (OverrideAvailabilityWindow(1080, 1200),),
    )
    upsert_res = UpsertSpecialAvailabilityResult(
        availability=UserAvailabilitySnapshot(user_id=222, overrides=(ov,)),
        timezone_info=tz_info,
        affected_overrides=(ov,),
        date_feedback=(
            SpecialOverrideDateFeedback(
                override=ov,
                effective_ranges=((1080, 1200),),
                already_covered_by_weekly=False,
            ),
        ),
        changed=True,
    )

    ix = _make_interaction()
    with (
        patch(
            "handlers.availability.slash.upsert_special_availability", new=AsyncMock(return_value=upsert_res)
        ) as m_up,
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_slash_availability_special_add(interaction=ix, schedule="Dec 18 6-8pm", mode="add")

    ix.response.defer.assert_awaited_once_with(ephemeral=True)
    m_up.assert_awaited_once_with(
        user=ix.user,
        raw_text="Dec 18 6-8pm",
        mode="add",
        ctx=GuildContext(guild_id=111, guild=ix.guild, bot=ix.client),
    )
    fb_view = _assert_allowed_mentions_none(ix.edit_original_response)["view"]
    assert isinstance(fb_view, SpecialOverrideFeedbackView)
    fb_view.stop()

    rej_ix = _make_interaction()
    tz_err = AvailabilityError.timezone_required(user_id=222)
    with patch("handlers.availability.slash.upsert_special_availability", new=AsyncMock(side_effect=tz_err)):
        await handle_slash_availability_special_add(interaction=rej_ix, schedule="Dec 18 6-8pm")
    assert get_command_metric_outcome(target=rej_ix) is MetricOutcome.REJECTED
    assert _assert_allowed_mentions_none(rej_ix.edit_original_response)["content"] == (
        format_availability_error_message(error=tz_err)
    )


async def test_handle_slash_availability_clear_scopes_expired_pruning_and_errors() -> None:
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_availability_clear(interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    bad_scope_ix = _make_interaction()
    await handle_slash_availability_clear(interaction=bad_scope_ix, scope="bogus")
    bad_scope_ix.response.defer.assert_not_awaited()
    assert get_command_metric_outcome(target=bad_scope_ix) is MetricOutcome.REJECTED

    # Empty active availability replies without opening confirmation view.
    empty_ix = _make_interaction()
    empty_state = _make_state(with_tz=True, weekly=False, active_ov=False, expired_ov=False)
    with (
        patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=empty_state)),
        patch("handlers.availability.slash.clear_user_availability", new=AsyncMock()) as mock_clear,
    ):
        await handle_slash_availability_clear(interaction=empty_ix, scope="weekly")
    mock_clear.assert_not_awaited()
    expected_msg = format_availability_cleared_message(
        result=ClearUserAvailabilityResult(
            availability=empty_state.snapshot,
            scope=AvailabilityClearScope.WEEKLY,
            weekly_windows_deleted=0,
            overrides_deleted=0,
            profile_deleted=False,
        )
    )
    assert _assert_allowed_mentions_none(empty_ix.edit_original_response)["content"] == expected_msg

    # Expired-only special rows are silently pruned instead of prompting confirmation (also for scope=ALL).
    expired_ix = _make_interaction()
    expired_state = _make_state(with_tz=True, weekly=True, active_ov=False, expired_ov=True)
    with (
        patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=expired_state)),
        patch("handlers.availability.slash.clear_user_availability", new=AsyncMock()) as mock_clear,
    ):
        await handle_slash_availability_clear(interaction=expired_ix, scope=AvailabilityClearScope.SPECIAL)
    mock_clear.assert_awaited_once_with(
        user=expired_ix.user,
        scope=AvailabilityClearScope.SPECIAL,
        ctx=GuildContext(guild_id=111, guild=expired_ix.guild, bot=expired_ix.client),
    )

    expired_all_ix = _make_interaction()
    expired_all_state = _make_state(with_tz=True, weekly=False, active_ov=False, expired_ov=True)
    with (
        patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=expired_all_state)),
        patch("handlers.availability.slash.clear_user_availability", new=AsyncMock()) as mock_clear_all,
    ):
        await handle_slash_availability_clear(interaction=expired_all_ix, scope=AvailabilityClearScope.ALL)
    mock_clear_all.assert_awaited_once_with(
        user=expired_all_ix.user,
        scope=AvailabilityClearScope.ALL,
        ctx=GuildContext(guild_id=111, guild=expired_all_ix.guild, bot=expired_all_ix.client),
    )
    assert (
        _assert_allowed_mentions_none(expired_all_ix.edit_original_response)["content"]
        == "You don't have any saved availability to clear."
    )

    # An HTTP failure when sending the empty-clear notice propagates cleanly without a duplicate edit.
    http_fail_ix = _make_interaction()
    http_fail_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with (
        patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=empty_state)),
        pytest.raises(discord.HTTPException),
    ):
        await handle_slash_availability_clear(interaction=http_fail_ix, scope="all")
    http_fail_ix.edit_original_response.assert_awaited_once()

    # Active availability renders AvailabilityClearConfirmView.
    confirm_ix = _make_interaction()
    active_state = _make_state(with_tz=True, weekly=True, active_ov=True)
    with (
        patch("handlers.availability.slash.load_user_availability", new=AsyncMock(return_value=active_state)),
        patch("handlers.availability.slash.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)),
    ):
        await handle_slash_availability_clear(interaction=confirm_ix, scope="all")
    confirm_view = _assert_allowed_mentions_none(confirm_ix.edit_original_response)["view"]
    assert isinstance(confirm_view, AvailabilityClearConfirmView)
    assert confirm_view.scope is AvailabilityClearScope.ALL
    confirm_view.stop()

    # DB error edits original response with GENERIC_ERROR.
    db_ix = _make_interaction()
    with patch(
        "handlers.availability.slash.load_user_availability",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_availability_clear(interaction=db_ix)
    assert get_command_metric_outcome(target=db_ix) is MetricOutcome.DB_ERROR
    assert _assert_allowed_mentions_none(db_ix.edit_original_response)["content"] == GENERIC_ERROR
