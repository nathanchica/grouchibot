import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
from sqlalchemy.exc import OperationalError

from data.rotation.constants import MAX_SLOT_PRIORITIES
from data.rotation.models import RotationSlot, RotationSlotPriority
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import (
    RotationRef,
    SlotPriorityEditorData,
    UpdateSlotPrioritiesOutcome,
)
from tests.factories import make_rotation, make_rotation_team
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import priority_view as priority_module
from views.rotation.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation.priority_view import SlotPriorityEditorView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _make_interaction(
    *,
    guild_id: int = 1,
    user_id: int = 100,
    message: object | None = None,
    client: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None))
    user = SimpleNamespace(id=user_id, display_name="Alice")
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        client=client if client is not None else SimpleNamespace(get_user=MagicMock(return_value=None)),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


def _assert_non_pinging_edit(edit_mock: AsyncMock, view: discord.ui.LayoutView) -> None:
    edit_mock.assert_awaited_once()
    kwargs = edit_mock.await_args.kwargs
    assert kwargs["view"] is view
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert allowed.everyone is False
    assert allowed.users is False
    assert allowed.roles is False


def _make_slot(
    *,
    team_id,
    name: str,
    priority_user_ids: tuple[int, ...] = (),
    sort_order: int = 1,
) -> RotationSlot:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    slot_id = uuid4()
    priorities = [RotationSlotPriority(slot_id=slot_id, user_id=uid, added_at=now) for uid in priority_user_ids]
    return RotationSlot(
        id=slot_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        priorities=priorities,
        created_at=now,
        updated_at=now,
    )


def test_slot_priority_editor_view_validation_initial_layout_and_4000_char_budget() -> None:
    rot_id = uuid4()
    team_id = uuid4()
    slot = _make_slot(team_id=team_id, name="*Top* [Lane]", priority_user_ids=(101, 102))
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="*ch19* [Main]", slots=(slot,))
    rot = make_rotation(id=rot_id, server_id=1, name="[Henesys] *Farm*", alias="h_n", teams=(team,))
    view_ctx = ViewContext(author_id=100, embed_color=0x123456)

    bad_rot = make_rotation(name="No ID", alias="noid")
    bad_rot.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"rotation\.id is required"):
        SlotPriorityEditorView(view_ctx=view_ctx, rotation=bad_rot, team=team, slot=slot)

    bad_team = make_rotation_team(rotation_id=rot_id, name="No ID")
    bad_team.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"team\.id is required"):
        SlotPriorityEditorView(view_ctx=view_ctx, rotation=rot, team=bad_team, slot=slot)

    bad_slot = _make_slot(team_id=team_id, name="No ID")
    bad_slot.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"slot\.id is required"):
        SlotPriorityEditorView(view_ctx=view_ctx, rotation=rot, team=team, slot=bad_slot)

    with pytest.raises(ValueError, match="positive integer"):
        SlotPriorityEditorView(view_ctx=view_ctx, rotation=rot, team=team, slot=slot, priority_user_ids=(0,))

    with pytest.raises(ValueError, match="positive integer"):
        SlotPriorityEditorView(view_ctx=view_ctx, rotation=rot, team=team, slot=slot, priority_user_ids=(True,))

    with pytest.raises(ValueError, match="cannot exceed 25"):
        SlotPriorityEditorView(
            view_ctx=view_ctx,
            rotation=rot,
            team=team,
            slot=slot,
            priority_user_ids=tuple(range(1, 27)),
        )

    # Empty priority pool renders empty state, empty default_values, and disables Clear Priority List.
    empty_slot = _make_slot(team_id=team_id, name="*Top* [Lane]", priority_user_ids=())
    empty_view = SlotPriorityEditorView(view_ctx=view_ctx, rotation=rot, team=team, slot=empty_slot)
    try:
        assert empty_view.timeout == ROTATION_VIEW_TIMEOUT_SECONDS
        assert empty_view.is_ephemeral is True
        assert empty_view.container.accent_color == 0x123456
        assert empty_view.user_select.min_values == 0
        assert empty_view.user_select.max_values == MAX_SLOT_PRIORITIES
        assert empty_view.user_select.default_values == []
        assert empty_view.user_select.disabled is False
        assert empty_view.clear_button.label == "Clear Priority List"
        assert empty_view.clear_button.style == discord.ButtonStyle.secondary
        assert empty_view.clear_button.disabled is True
        assert empty_view.done_button.label == "Done"
        assert empty_view.done_button.style == discord.ButtonStyle.secondary
        assert empty_view.done_button.disabled is False

        empty_text = _collect_text(empty_view.container)
        assert "## Priority Members - \\*Top\\* \\[Lane\\]" in empty_text
        assert "[h\\_n] \\[Henesys\\] \\*Farm\\* | Team: **\\*ch19\\* \\[Main\\]**" in empty_text
        assert "**Current Priority Members (0/25)**" in empty_text
        assert "*No priority members configured.*" in empty_text
        assert empty_view.content_length() < 4000
        assert "\u2014" not in empty_text
    finally:
        empty_view.stop()

    # Populated priority pool via from_editor_data pre-populates UserSelect.default_values and profile links.
    data = SlotPriorityEditorData(
        rotation=rot,
        team=team,
        slot=slot,
        priority_user_ids=(101, 102),
        display_names={"101": "*Alice* [1]", "102": "Bob"},
    )
    populated_view = SlotPriorityEditorView.from_editor_data(view_ctx=view_ctx, data=data)
    try:
        assert [dv.id for dv in populated_view.user_select.default_values] == [101, 102]
        assert all(dv.type is discord.SelectDefaultValueType.user for dv in populated_view.user_select.default_values)
        assert populated_view.clear_button.disabled is False
        populated_text = _collect_text(populated_view.container)
        assert "**Current Priority Members (2/25)**" in populated_text
        assert "](https://discord.com/users/101)" in populated_text
        assert "[Bob](https://discord.com/users/102)" in populated_text
        assert "\u2014" not in populated_text
    finally:
        populated_view.stop()

    # Worst-case 25 priority members + max-length escaped names stays well below Discord's 4,000-char limit.
    max_rot = make_rotation(id=rot_id, server_id=1, name="*_" * 25, alias="_" * 8)
    max_team = make_rotation_team(id=team_id, rotation_id=rot_id, name="[]" * 25)
    max_slot = _make_slot(team_id=team_id, name="*[" * 15)
    max_ids = tuple(10_000_000_000_000_000 + i for i in range(25))
    max_names = {str(uid): "*_[MaxName]*_" * 2 for uid in max_ids}
    max_view = SlotPriorityEditorView(
        view_ctx=view_ctx,
        rotation=max_rot,
        team=max_team,
        slot=max_slot,
        priority_user_ids=max_ids,
        display_names=max_names,
    )
    try:
        assert len(max_view.user_select.default_values) == 25
        assert max_view.content_length() < 4000
    finally:
        max_view.stop()


async def test_slot_priority_editor_view_select_noop_clear_done_and_caller_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot_id = uuid4()
    team_id = uuid4()
    slot = _make_slot(team_id=team_id, name="Top", priority_user_ids=())
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch19", slots=(slot,))
    rot = make_rotation(id=rot_id, server_id=1, name="Henesys Map", alias="hene", teams=(team,))
    bot_client = SimpleNamespace(get_user=MagicMock(return_value=None))

    view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100, bot=bot_client),  # type: ignore[arg-type]
        rotation=rot,
        team=team,
        slot=slot,
    )
    try:
        update_mock = AsyncMock()
        monkeypatch.setattr(priority_module, "update_slot_priorities", update_mock)

        # Non-caller rejected on UserSelect, Clear Priority List, and Done without calling service.
        user_101 = SimpleNamespace(id=101, bot=False, system=False, display_name="Alice")
        view.user_select._values = [user_101]  # type: ignore[assignment]
        denied_select = _make_interaction(user_id=999)
        await view.user_select.callback(denied_select)  # type: ignore[arg-type]
        assert denied_select.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR

        denied_clear = _make_interaction(user_id=999)
        await view.clear_button.callback(denied_clear)  # type: ignore[arg-type]
        assert denied_clear.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR

        denied_done = _make_interaction(user_id=999)
        await view.done_button.callback(denied_done)  # type: ignore[arg-type]
        assert denied_done.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR
        assert view.is_finished() is False
        update_mock.assert_not_awaited()

        # Selecting members updates priority_user_ids, display_names, default_values, Clear button, and names.
        renamed_slot = RotationSlot(
            id=slot.id,
            team_id=team_id,
            name="Top Renamed",
            sort_order=1,
            priorities=[],
            created_at=slot.created_at,
            updated_at=slot.updated_at,
        )
        renamed_team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch20", slots=(renamed_slot,))
        renamed_rot = make_rotation(id=rot_id, server_id=1, name="Leafre Map", alias="hene", teams=(renamed_team,))
        user_102 = SimpleNamespace(id=102, bot=False, system=False, display_name="Bob")
        view.user_select._values = [user_101, user_102, user_101]  # type: ignore[assignment]
        save_mock = AsyncMock(
            return_value=UpdateSlotPrioritiesOutcome(
                rotation=renamed_rot,
                team=renamed_team,
                slot=renamed_slot,
                priority_user_ids=(101, 102),
                previous_priority_user_ids=(),
                display_names={"101": "Alice", "102": "Bob"},
            )
        )
        monkeypatch.setattr(priority_module, "update_slot_priorities", save_mock)

        save_inter = _make_interaction(user_id=100, client=bot_client)
        await view.user_select.callback(save_inter)  # type: ignore[arg-type]
        save_mock.assert_awaited_once_with(
            ctx=GuildContext(guild_id=1, guild=save_inter.guild, bot=bot_client),
            actor=save_inter.user,
            rotation=RotationRef.by_id(rot_id),
            slot_id=slot.id,
            user_ids=(101, 102),
            existing_display_names={"101": "Alice", "102": "Bob"},
        )
        assert view.priority_user_ids == (101, 102)
        assert [dv.id for dv in view.user_select.default_values] == [101, 102]
        assert view.clear_button.disabled is False
        saved_text = _collect_text(view.container)
        assert "## Priority Members - Top Renamed" in saved_text
        assert "[hene] Leafre Map | Team: **ch20**" in saved_text
        assert "Updated priority members for this slot (2/25)." in saved_text
        assert "**Current Priority Members (2/25)**" in saved_text
        assert "[Alice](https://discord.com/users/101)" in saved_text
        assert "[Bob](https://discord.com/users/102)" in saved_text
        assert "\u2014" not in saved_text
        _assert_non_pinging_edit(save_inter.edit_original_response, view)

        # Submitting same user ID set in different order reports "No changes were made."
        view.user_select._values = [user_102, user_101]  # type: ignore[assignment]
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(
                return_value=UpdateSlotPrioritiesOutcome(
                    rotation=renamed_rot,
                    team=renamed_team,
                    slot=renamed_slot,
                    priority_user_ids=(101, 102),
                    previous_priority_user_ids=(101, 102),
                    display_names={"101": "Alice", "102": "Bob"},
                )
            ),
        )
        noop_inter = _make_interaction(user_id=100)
        await view.user_select.callback(noop_inter)  # type: ignore[arg-type]
        assert "No changes were made." in _collect_text(view.container)
        _assert_non_pinging_edit(noop_inter.edit_original_response, view)

        # Clearing via Clear Priority List button passes user_ids=() and disables Clear button.
        clear_mock = AsyncMock(
            return_value=UpdateSlotPrioritiesOutcome(
                rotation=renamed_rot,
                team=renamed_team,
                slot=renamed_slot,
                priority_user_ids=(),
                previous_priority_user_ids=(101, 102),
                display_names={},
            )
        )
        monkeypatch.setattr(priority_module, "update_slot_priorities", clear_mock)
        clear_inter = _make_interaction(user_id=100, client=bot_client)
        await view.clear_button.callback(clear_inter)  # type: ignore[arg-type]
        clear_mock.assert_awaited_once_with(
            ctx=GuildContext(guild_id=1, guild=clear_inter.guild, bot=bot_client),
            actor=clear_inter.user,
            rotation=RotationRef.by_id(rot_id),
            slot_id=slot.id,
            user_ids=(),
            existing_display_names={"101": "Alice", "102": "Bob"},
        )
        assert view.priority_user_ids == ()
        assert view.user_select.default_values == []
        assert view.clear_button.disabled is True
        cleared_text = _collect_text(view.container)
        assert "Cleared priority members for this slot." in cleared_text
        assert "*No priority members configured.*" in cleared_text
        _assert_non_pinging_edit(clear_inter.edit_original_response, view)

        # Done button disables controls, stops view, hides hint, and prevents timeout overwrite.
        done_inter = _make_interaction(user_id=100)
        await view.done_button.callback(done_inter)  # type: ignore[arg-type]
        assert view.is_finished() is True
        assert view.user_select.disabled is True
        assert view.clear_button.disabled is True
        assert view.done_button.disabled is True
        done_text = _collect_text(view.container)
        assert "## Priority Members - Top Renamed (Closed)" in done_text
        assert "Finished editing slot priority members." in done_text
        assert "Select up to 25 permanent roster members" not in done_text
        _assert_non_pinging_edit(done_inter.response.edit_message, view)

        post_done_timeout_inter = _make_interaction(user_id=100)
        view.interaction = post_done_timeout_inter  # type: ignore[assignment]
        await view.on_timeout()
        post_done_timeout_inter.edit_original_response.assert_not_awaited()
    finally:
        view.stop()


async def test_slot_priority_editor_view_non_roster_bot_capacity_and_db_error_snapback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot_id = uuid4()
    team_id = uuid4()
    slot = _make_slot(team_id=team_id, name="Top", priority_user_ids=(101,))
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch19", slots=(slot,))
    rot = make_rotation(id=rot_id, server_id=1, name="Henesys Map", alias="hene", teams=(team,))

    view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        slot=slot,
        display_names={"101": "Alice"},
    )
    try:
        # 1. PRIORITY_NOT_ROSTER_MEMBER keeps saved pool intact, resets default_values, and snaps UI back.
        outsider = SimpleNamespace(id=303, bot=False, system=False, display_name="Outsider")
        view.user_select._values = [SimpleNamespace(id=101, bot=False, system=False, display_name="Alice"), outsider]  # type: ignore[assignment]
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(
                side_effect=RotationError.priority_not_roster_member(
                    user_ids=(303,),
                    slot_name="Top",
                    team_name="ch19",
                    alias="hene",
                )
            ),
        )
        non_member_inter = _make_interaction(user_id=100)
        await view.user_select.callback(non_member_inter)  # type: ignore[arg-type]
        assert view.is_finished() is False
        assert view.priority_user_ids == (101,)
        assert "303" not in view.display_names
        assert [dv.id for dv in view.user_select.default_values] == [101]
        assert view.clear_button.disabled is False
        _assert_non_pinging_edit(non_member_inter.edit_original_response, view)
        msg = non_member_inter.followup.send.await_args.args[0]
        assert "<@303>" in msg
        assert "/rotation member add" in msg
        assert non_member_inter.followup.send.await_args.kwargs["ephemeral"] is True

        # 2. Bot selected in UserSelect is rejected before calling update_slot_priorities and snaps back.
        update_spy = AsyncMock()
        monkeypatch.setattr(priority_module, "update_slot_priorities", update_spy)
        bot_user = SimpleNamespace(id=999, bot=True, system=False, display_name="GrouchiBot")
        view.user_select._values = [bot_user]  # type: ignore[assignment]
        bot_inter = _make_interaction(user_id=100)
        await view.user_select.callback(bot_inter)  # type: ignore[arg-type]
        update_spy.assert_not_awaited()
        assert view.is_finished() is False
        assert view.priority_user_ids == (101,)
        assert [dv.id for dv in view.user_select.default_values] == [101]
        _assert_non_pinging_edit(bot_inter.edit_original_response, view)
        assert "bot" in bot_inter.followup.send.await_args.args[0].lower()
        assert bot_inter.followup.send.await_args.kwargs["ephemeral"] is True

        # 3. System user is also rejected cleanly before calling update_slot_priorities.
        sys_user = SimpleNamespace(id=998, bot=False, system=True, display_name="Discord")
        view.user_select._values = [sys_user]  # type: ignore[assignment]
        sys_inter = _make_interaction(user_id=100)
        await view.user_select.callback(sys_inter)  # type: ignore[arg-type]
        update_spy.assert_not_awaited()
        assert "system account" in sys_inter.followup.send.await_args.args[0]
        assert [dv.id for dv in view.user_select.default_values] == [101]

        # 4. PRIORITY_CAPACITY_REACHED snaps back default_values and notifies ephemerally.
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(side_effect=RotationError.priority_capacity_reached(slot_name="Top", max_priorities=25)),
        )
        view.user_select._values = [SimpleNamespace(id=202, bot=False, system=False, display_name="Bob")]  # type: ignore[assignment]
        cap_inter = _make_interaction(user_id=100)
        await view.user_select.callback(cap_inter)  # type: ignore[arg-type]
        assert [dv.id for dv in view.user_select.default_values] == [101]
        _assert_non_pinging_edit(cap_inter.edit_original_response, view)
        assert "25 priority members" in cap_inter.followup.send.await_args.args[0]

        # 5. Unexpected DB OperationalError snaps back UI and sends GENERIC_ERROR ephemerally.
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(side_effect=OperationalError("INSERT", {}, Exception("down"))),
        )
        db_inter = _make_interaction(user_id=100)
        await view.user_select.callback(db_inter)  # type: ignore[arg-type]
        assert view.is_finished() is False
        assert view.priority_user_ids == (101,)
        assert [dv.id for dv in view.user_select.default_values] == [101]
        _assert_non_pinging_edit(db_inter.edit_original_response, view)
        db_inter.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    finally:
        view.stop()


async def test_slot_priority_editor_view_unavailable_permission_loss_and_timeout_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot_id = uuid4()
    team_id = uuid4()
    slot = _make_slot(team_id=team_id, name="Bottom", priority_user_ids=(101,))
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch20", slots=(slot,))
    rot = make_rotation(id=rot_id, server_id=1, name="Leafre Map", alias="leaf", teams=(team,))

    # 1. ROTATION_NOT_FOUND renders Slot Unavailable, stops view, and notifies caller.
    rot_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot_id))),
        )
        rot_inter = _make_interaction(user_id=100)
        await rot_view.clear_button.callback(rot_inter)  # type: ignore[arg-type]
        assert rot_view.is_finished() is True
        assert rot_view.user_select.disabled is True
        assert rot_view.clear_button.disabled is True
        assert rot_view.done_button.disabled is True
        rot_text = _collect_text(rot_view.container)
        assert "## Slot Unavailable" in rot_text
        assert ROTATION_NO_LONGER_EXISTS_ERROR in rot_text
        _assert_non_pinging_edit(rot_inter.edit_original_response, rot_view)
        rot_inter.followup.send.assert_awaited_once_with(ROTATION_NO_LONGER_EXISTS_ERROR, ephemeral=True)

        # Calling on_timeout afterward leaves Slot Unavailable intact without re-editing.
        rot_view.interaction = _make_interaction(user_id=100)  # type: ignore[assignment]
        await rot_view.on_timeout()
        rot_view.interaction.edit_original_response.assert_not_awaited()
    finally:
        rot_view.stop()

    # 2. SLOT_NOT_FOUND renders known slot/team names (not UUID), disables controls, and stops view.
    slot_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(side_effect=RotationError.slot_not_found(slot_name=str(slot.id), alias="leaf")),
        )
        slot_inter = _make_interaction(user_id=100)
        await slot_view.clear_button.callback(slot_inter)  # type: ignore[arg-type]
        assert slot_view.is_finished() is True
        slot_text = _collect_text(slot_view.container)
        assert "## Slot Unavailable" in slot_text
        assert "Slot **Bottom** in team **ch20** no longer exists in this rotation." in slot_text
        assert str(slot.id) not in slot_text
        _assert_non_pinging_edit(slot_inter.edit_original_response, slot_view)
        slot_inter.followup.send.assert_awaited_once_with(
            "Slot **Bottom** in team **ch20** no longer exists in this rotation.",
            ephemeral=True,
        )
    finally:
        slot_view.stop()

    # 3. TEAM_NOT_FOUND also renders clean Slot Unavailable message naming the team.
    team_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(side_effect=RotationError.team_not_found(team_name=str(team_id), alias="leaf")),
        )
        team_inter = _make_interaction(user_id=100)
        await team_view.clear_button.callback(team_inter)  # type: ignore[arg-type]
        assert team_view.is_finished() is True
        team_text = _collect_text(team_view.container)
        assert "Team **ch20** no longer exists in this rotation." in team_text
        assert str(team_id) not in team_text
    finally:
        team_view.stop()

    # 4. PERMISSION_DENIED resets select defaults, disables controls, stops view, and sends notice.
    perm_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        perm_view.user_select._values = [SimpleNamespace(id=202, bot=False, system=False, display_name="Bob")]  # type: ignore[assignment]
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(
                side_effect=RotationError.permission_denied(
                    action="slot_priority",
                    alias="leaf",
                    is_leaderless=False,
                )
            ),
        )
        perm_inter = _make_interaction(user_id=100)
        await perm_view.user_select.callback(perm_inter)  # type: ignore[arg-type]
        assert perm_view.is_finished() is True
        assert perm_view.user_select.disabled is True
        assert perm_view.clear_button.disabled is True
        assert perm_view.done_button.disabled is True
        assert [dv.id for dv in perm_view.user_select.default_values] == [101]
        perm_text = _collect_text(perm_view.container)
        assert "## Priority Members - Bottom (Closed)" in perm_text
        assert "Only a rotation leader or a server admin can manage slot priorities in `leaf`." in perm_text
        assert "Select up to 25 permanent roster members" not in perm_text
        _assert_non_pinging_edit(perm_inter.edit_original_response, perm_view)
        assert "manage slot priorities in `leaf`" in perm_inter.followup.send.await_args.args[0]
        assert perm_inter.followup.send.await_args.kwargs["ephemeral"] is True
    finally:
        perm_view.stop()

    # 5. AdminPermissionError also locks editor cleanly and sends ADMIN_PERMISSION_ERROR.
    admin_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        monkeypatch.setattr(priority_module, "update_slot_priorities", AsyncMock(side_effect=AdminPermissionError()))
        admin_inter = _make_interaction(user_id=100)
        await admin_view.clear_button.callback(admin_inter)  # type: ignore[arg-type]
        assert admin_view.is_finished() is True
        assert admin_view.user_select.disabled is True
        assert "## Priority Members - Bottom (Closed)" in _collect_text(admin_view.container)
        admin_inter.followup.send.assert_awaited_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)
    finally:
        admin_view.stop()

    # 6. Ephemeral timeout disables controls, shows (Timed Out), hides hint, and edits original response.
    timeout_inter = _make_interaction(user_id=100)
    timeout_view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        slot=slot,
        is_ephemeral=True,
        interaction=timeout_inter,  # type: ignore[arg-type]
    )
    try:
        await timeout_view.on_timeout()
        assert timeout_view.is_finished() is True
        assert timeout_view.user_select.disabled is True
        assert timeout_view.clear_button.disabled is True
        assert timeout_view.done_button.disabled is True
        timeout_text = _collect_text(timeout_view.container)
        assert "## Priority Members - Bottom (Timed Out)" in timeout_text
        assert "Run `/rotation slot priority` again to continue." in timeout_text
        assert "Select up to 25 permanent roster members" not in timeout_text
        assert "\u2014" not in timeout_text
        _assert_non_pinging_edit(timeout_inter.edit_original_response, timeout_view)
    finally:
        timeout_view.stop()

    # 7. Public timeout captures interaction.message on first click and edits via message.edit.
    pub_msg = SimpleNamespace(id=555, edit=AsyncMock())
    pub_view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        slot=slot,
        is_ephemeral=False,
    )
    try:
        monkeypatch.setattr(
            priority_module,
            "update_slot_priorities",
            AsyncMock(
                side_effect=RotationError.priority_not_roster_member(
                    user_ids=(303,),
                    slot_name="Bottom",
                    team_name="ch20",
                    alias="leaf",
                )
            ),
        )
        pub_view.user_select._values = [SimpleNamespace(id=303, bot=False, system=False, display_name="Outsider")]  # type: ignore[assignment]
        pub_inter = _make_interaction(user_id=100, message=pub_msg)
        await pub_view.user_select.callback(pub_inter)  # type: ignore[arg-type]
        await pub_view.on_timeout()
        _assert_non_pinging_edit(pub_msg.edit, pub_view)
    finally:
        pub_view.stop()

    # 8. Timeout firing during an in-flight recoverable update waits until unlocked, then finalizes timeout.
    busy_started = asyncio.Event()
    release_busy = asyncio.Event()

    async def _slow_non_roster(**_kwargs: object) -> None:
        busy_started.set()
        await release_busy.wait()
        raise RotationError.priority_not_roster_member(user_ids=(303,), slot_name="Bottom", team_name="ch20")

    race_inter = _make_interaction(user_id=100)
    race_view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        slot=slot,
        is_ephemeral=True,
        interaction=race_inter,  # type: ignore[arg-type]
    )
    try:
        monkeypatch.setattr(priority_module, "update_slot_priorities", _slow_non_roster)
        race_view.user_select._values = [SimpleNamespace(id=303, bot=False, system=False, display_name="Outsider")]  # type: ignore[assignment]
        task = asyncio.create_task(race_view.user_select.callback(_make_interaction(user_id=100)))  # type: ignore[arg-type]
        await busy_started.wait()
        # Duplicate clear while busy is ignored without triggering a second service call.
        await race_view.clear_button.callback(_make_interaction(user_id=100))  # type: ignore[arg-type]
        await race_view.on_timeout()
        race_inter.edit_original_response.assert_not_awaited()
        release_busy.set()
        await task
        assert race_view.is_finished() is True
        assert race_view.user_select.disabled is True
        assert "## Priority Members - Bottom (Timed Out)" in _collect_text(race_view.container)
        _assert_non_pinging_edit(race_inter.edit_original_response, race_view)
    finally:
        race_view.stop()

    # 9. Ephemeral timeout tolerates expired interaction (NotFound) and missing interaction reference.
    gone_inter = _make_interaction(user_id=100)
    gone_inter.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(
            response=SimpleNamespace(status=404, reason="Not Found"),  # type: ignore[arg-type]
            message="gone",
        )
    )
    gone_view = SlotPriorityEditorView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        slot=slot,
        is_ephemeral=True,
        interaction=gone_inter,  # type: ignore[arg-type]
    )
    try:
        await gone_view.on_timeout()
        _assert_non_pinging_edit(gone_inter.edit_original_response, gone_view)
    finally:
        gone_view.stop()

    no_ix_view = SlotPriorityEditorView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team, slot=slot)
    try:
        no_ix_view.message = SimpleNamespace(id=556, edit=AsyncMock())  # type: ignore[assignment]
        await no_ix_view.on_timeout()
        no_ix_view.message.edit.assert_not_awaited()
    finally:
        no_ix_view.stop()
