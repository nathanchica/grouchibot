from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
from sqlalchemy.exc import OperationalError

from data.party.constants import PartyAccess, PartyCategory
from data.party.models import Party
from services.context import GuildContext
from services.party.errors import PartyError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES, PartyRef, UpdatePartyChannelResult
from tests.factories import make_party, make_party_member
from utils.constants import GENERIC_ERROR
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.party import channel_view as channel_module
from views.party.channel_view import (
    ClearPartyChannelButton,
    DonePartyChannelButton,
    PartyChannelEditView,
    PartyChannelSelect,
)
from views.party.formatting import PARTY_NO_LONGER_EXISTS_ERROR, PARTY_VIEW_TIMEOUT_SECONDS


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
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.get_channel_or_thread.return_value = None
    user = SimpleNamespace(
        id=user_id,
        display_name="Alice",
        display_avatar=SimpleNamespace(url=f"https://cdn.example/{user_id}.png"),
    )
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


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


def _make_party(
    *,
    alias: str = "zak",
    name: str = "Zakum Run",
    channel_id: int | None = None,
) -> Party:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(user_id=100, joined_at=curr_time, bio="Bishop")
    return make_party(
        id=uuid4(),
        server_id=1,
        name=name,
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description="Bring potions",
        channel_id=channel_id,
        leader_ids=(100,),
        members=(member,),
        created_by=100,
        created_at=curr_time,
        updated_at=curr_time,
    )


def _copy_party(party: Party, **updates: Any) -> Party:
    members = updates.pop(
        "members",
        [
            make_party_member(
                user_id=m.user_id,
                membership_type=m.membership_type,
                bio=m.bio,
                joined_at=m.joined_at,
                expires_at=m.expires_at,
            )
            for m in party.members
        ],
    )
    has_id_override = "id" in updates
    party_id = updates.pop("id", party.id)
    copied = make_party(
        id=uuid4() if party_id is None else party_id,
        server_id=updates.pop("server_id", party.server_id),
        name=updates.pop("name", party.name),
        alias=updates.pop("alias", party.alias),
        category=updates.pop("category", party.category),
        access=updates.pop("access", party.access),
        description=updates.pop("description", party.description),
        role_id=updates.pop("role_id", party.role_id),
        channel_id=updates.pop("channel_id", party.channel_id),
        created_by=updates.pop("created_by", party.created_by),
        leader_ids=updates.pop("leader_ids", party.leader_ids),
        members=members,
        created_at=updates.pop("created_at", party.created_at),
        updated_at=updates.pop("updated_at", party.updated_at),
    )
    if has_id_override and party_id is None:
        copied.id = None  # type: ignore[assignment]
    return copied


def test_party_channel_edit_view_initial_layouts_and_uncached_channel_rendering() -> None:
    party_without_channel = _make_party(channel_id=None)
    with pytest.raises(ValueError, match=r"party\.id is required"):
        PartyChannelEditView(
            view_ctx=ViewContext(author_id=100),
            party=_copy_party(party_without_channel, id=None),
        )

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_channel_or_thread.return_value = None

    unset_view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100, embed_color=0xABCDEF, guild=guild),
        party=party_without_channel,
    )
    assert unset_view.timeout == PARTY_VIEW_TIMEOUT_SECONDS
    assert unset_view.container.accent_color == 0xABCDEF
    assert isinstance(unset_view.channel_select, PartyChannelSelect)
    assert isinstance(unset_view.clear_button, ClearPartyChannelButton)
    assert isinstance(unset_view.done_button, DonePartyChannelButton)
    assert unset_view.channel_select.channel_types == list(ALLOWED_PARTY_CHANNEL_TYPES)
    assert unset_view.channel_select.placeholder == "Select a text channel or thread (clear to detach)..."
    assert unset_view.channel_select.min_values == 0
    assert unset_view.channel_select.max_values == 1
    assert unset_view.channel_select.default_values == []
    assert unset_view.channel_select.disabled is False
    assert unset_view.clear_button.label == "Clear Channel"
    assert unset_view.clear_button.style == discord.ButtonStyle.secondary
    assert unset_view.clear_button.disabled is True
    assert unset_view.done_button.label == "Done"
    assert unset_view.done_button.style == discord.ButtonStyle.secondary
    assert unset_view.done_button.disabled is False

    unset_text = _collect_text(unset_view.container)
    assert unset_text.startswith("## [zak] Zakum Run\n")
    assert "Use the selector below to attach a text channel or thread to this party." in unset_text
    assert "**Attached Channel**\nNot set" in unset_text
    assert unset_view.content_length() < 4000

    # Uncached private/archived thread ID must still render as <#id> and pre-populate select default_values.
    party_with_channel = _make_party(alias="_" * 8, name="*" * 50, channel_id=987654321012345678)
    set_view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100, guild=guild),
        party=party_with_channel,
    )
    guild.get_channel_or_thread.assert_not_called()
    assert len(set_view.channel_select.default_values) == 1
    assert set_view.channel_select.default_values[0].id == 987654321012345678
    assert set_view.channel_select.default_values[0].type == discord.SelectDefaultValueType.channel
    assert set_view.clear_button.disabled is False
    set_text = _collect_text(set_view.container)
    assert f"## [{'\\_' * 8}] {'\\*' * 50}" in set_text
    assert "**Attached Channel**\n<#987654321012345678>" in set_text
    assert set_view.content_length() < 4000


async def test_party_channel_edit_view_select_replace_noop_clear_and_caller_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial_party = _make_party(channel_id=None)
    bot_client = SimpleNamespace(get_user=MagicMock(return_value=None))
    view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233, bot=bot_client),  # type: ignore[arg-type]
        party=initial_party,
    )

    # Non-caller is rejected before update_party_channel runs.
    defer_auth_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(channel_module, "defer_and_authorize_caller_interaction", defer_auth_mock)
    update_mock = AsyncMock()
    monkeypatch.setattr(channel_module, "update_party_channel", update_mock)

    selected_thread = SimpleNamespace(
        id=555,
        guild_id=1,
        type=discord.ChannelType.private_thread,
    )
    view.channel_select._values = [selected_thread]  # type: ignore[assignment]
    denied_select_ix = _make_interaction(user_id=999)
    await view.channel_select.callback(denied_select_ix)  # type: ignore[arg-type]
    defer_auth_mock.assert_awaited_once_with(
        interaction=denied_select_ix,
        author_id=100,
        caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
    )

    denied_clear_ix = _make_interaction(user_id=999)
    await view.clear_button.callback(denied_clear_ix)  # type: ignore[arg-type]
    update_mock.assert_not_awaited()

    monkeypatch.setattr(channel_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_done_ix = _make_interaction(user_id=999)
    await view.done_button.callback(denied_done_ix)  # type: ignore[arg-type]
    assert view.is_finished() is False
    denied_done_ix.response.edit_message.assert_not_awaited()

    # Selecting a thread attaches it, reflects concurrent rename, and enables Clear Channel.
    monkeypatch.setattr(channel_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    attached_party = _copy_party(initial_party, alias="zkm", name="Chaos Zakum", channel_id=555)
    update_mock = AsyncMock(
        return_value=UpdatePartyChannelResult(
            party=attached_party,
            previous_channel_id=None,
            changed=True,
        )
    )
    monkeypatch.setattr(channel_module, "update_party_channel", update_mock)

    attach_ix = _make_interaction(client=bot_client)
    await view.channel_select.callback(attach_ix)  # type: ignore[arg-type]
    update_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=attach_ix.guild, bot=bot_client),  # type: ignore[arg-type]
        actor=attach_ix.user,
        party=PartyRef.by_id(initial_party.id),
        channel=selected_thread,
    )
    assert view.party is attached_party
    assert [dv.id for dv in view.channel_select.default_values] == [555]
    assert view.clear_button.disabled is False
    rendered_attached = _collect_text(view.container)
    assert rendered_attached.startswith("## [zkm] Chaos Zakum\nAttached <#555> to this party.\n")
    assert "**Attached Channel**\n<#555>" in rendered_attached
    _assert_non_pinging_view_edit(attach_ix.edit_original_response, view)
    attach_ix.followup.send.assert_not_awaited()

    # No-op selection renders "No changes were made." and surfaces any expired-member role warnings ephemerally.
    noop_update_mock = AsyncMock(
        return_value=UpdatePartyChannelResult(
            party=attached_party,
            previous_channel_id=555,
            changed=False,
            role_warnings=("expired_role_unassign_missing_permissions",),
        )
    )
    monkeypatch.setattr(channel_module, "update_party_channel", noop_update_mock)
    noop_ix = _make_interaction()
    await view.channel_select.callback(noop_ix)  # type: ignore[arg-type]
    assert "No changes were made." in _collect_text(view.container)
    _assert_non_pinging_view_edit(noop_ix.edit_original_response, view)
    noop_ix.followup.send.assert_awaited_once()
    assert "expired temporary member(s)" in noop_ix.followup.send.call_args.args[0]
    assert noop_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # Clearing via dropdown (values=[]) clears channel_id and disables Clear Channel.
    cleared_party = _copy_party(attached_party, channel_id=None)
    clear_mock = AsyncMock(
        return_value=UpdatePartyChannelResult(
            party=cleared_party,
            previous_channel_id=555,
            changed=True,
        )
    )
    monkeypatch.setattr(channel_module, "update_party_channel", clear_mock)
    view.channel_select._values = []
    dropdown_clear_ix = _make_interaction(client=bot_client)
    await view.channel_select.callback(dropdown_clear_ix)  # type: ignore[arg-type]
    clear_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=dropdown_clear_ix.guild, bot=bot_client),  # type: ignore[arg-type]
        actor=dropdown_clear_ix.user,
        party=PartyRef.by_id(initial_party.id),
        channel=None,
    )
    assert view.channel_select.default_values == []
    assert view.clear_button.disabled is True
    rendered_cleared = _collect_text(view.container)
    assert "Cleared the attached channel." in rendered_cleared
    assert "**Attached Channel**\nNot set" in rendered_cleared
    _assert_non_pinging_view_edit(dropdown_clear_ix.edit_original_response, view)

    # Re-attach then clear via ClearPartyChannelButton.
    reattached_party = _copy_party(cleared_party, channel_id=777)
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(
            return_value=UpdatePartyChannelResult(
                party=reattached_party,
                previous_channel_id=None,
                changed=True,
            )
        ),
    )
    view.channel_select._values = [SimpleNamespace(id=777, guild_id=1, type=discord.ChannelType.text)]  # type: ignore[assignment]
    await view.channel_select.callback(_make_interaction())  # type: ignore[arg-type]
    assert [dv.id for dv in view.channel_select.default_values] == [777]
    assert view.clear_button.disabled is False

    button_clear_mock = AsyncMock(
        return_value=UpdatePartyChannelResult(
            party=cleared_party,
            previous_channel_id=777,
            changed=True,
        )
    )
    monkeypatch.setattr(channel_module, "update_party_channel", button_clear_mock)
    button_clear_ix = _make_interaction(client=bot_client)
    await view.clear_button.callback(button_clear_ix)  # type: ignore[arg-type]
    button_clear_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=button_clear_ix.guild, bot=bot_client),  # type: ignore[arg-type]
        actor=button_clear_ix.user,
        party=PartyRef.by_id(initial_party.id),
        channel=None,
    )
    assert view.channel_select.default_values == []
    assert view.clear_button.disabled is True
    assert "Cleared the attached channel." in _collect_text(view.container)
    _assert_non_pinging_view_edit(button_clear_ix.edit_original_response, view)


async def test_party_channel_edit_view_handles_conflict_invalid_type_and_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted_party = _make_party(channel_id=555)
    view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100),
        party=persisted_party,
    )

    monkeypatch.setattr(channel_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))

    # CHANNEL_ALREADY_ATTACHED resets select default_values back to persisted 555 and sends ephemeral error.
    conflict_channel = SimpleNamespace(id=888, guild_id=1, type=discord.ChannelType.text)
    view.channel_select._values = [conflict_channel]  # type: ignore[assignment]
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(side_effect=PartyError.channel_already_attached(channel_id=888, conflict_alias="boss1")),
    )
    conflict_ix = _make_interaction()
    await view.channel_select.callback(conflict_ix)  # type: ignore[arg-type]
    assert view.is_finished() is False
    assert view.party.channel_id == 555
    assert [dv.id for dv in view.channel_select.default_values] == [555]
    assert view.clear_button.disabled is False
    _assert_non_pinging_view_edit(conflict_ix.edit_original_response, view)
    conflict_ix.followup.send.assert_awaited_once()
    assert "<#888> is already attached to party `boss1`." in conflict_ix.followup.send.call_args.args[0]
    assert conflict_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # CHANNEL_INVALID_TYPE also resets select default_values and sends ephemeral error.
    bad_channel = SimpleNamespace(id=999, guild_id=1, type=discord.ChannelType.voice)
    view.channel_select._values = [bad_channel]  # type: ignore[assignment]
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(side_effect=PartyError.channel_invalid_type(channel_id=999)),
    )
    invalid_ix = _make_interaction()
    await view.channel_select.callback(invalid_ix)  # type: ignore[arg-type]
    assert view.is_finished() is False
    assert [dv.id for dv in view.channel_select.default_values] == [555]
    _assert_non_pinging_view_edit(invalid_ix.edit_original_response, view)
    invalid_ix.followup.send.assert_awaited_once()
    assert "Only text channels, public threads, and private threads" in invalid_ix.followup.send.call_args.args[0]

    # Unexpected DB error sends GENERIC_ERROR ephemerally without editing the card.
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(side_effect=OperationalError("UPDATE parties", {}, Exception("down"))),
    )
    db_err_ix = _make_interaction()
    await view.channel_select.callback(db_err_ix)  # type: ignore[arg-type]
    assert view.is_finished() is False
    assert [dv.id for dv in view.channel_select.default_values] == [555]
    db_err_ix.edit_original_response.assert_not_awaited()
    db_err_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_party_channel_edit_view_handles_deleted_demoted_done_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party(channel_id=555)
    monkeypatch.setattr(channel_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(channel_module, "authorize_caller_interaction", AsyncMock(return_value=True))

    # 1. PARTY_NOT_FOUND disables controls, stops view, renders deleted state, and sends notice.
    deleted_view = PartyChannelEditView(view_ctx=ViewContext(author_id=100), party=party)
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    deleted_ix = _make_interaction()
    await deleted_view.clear_button.callback(deleted_ix)  # type: ignore[arg-type]
    assert deleted_view.is_finished() is True
    assert deleted_view.channel_select.disabled is True
    assert deleted_view.clear_button.disabled is True
    assert deleted_view.done_button.disabled is True
    deleted_text = _collect_text(deleted_view.container)
    assert deleted_text.startswith("## Party Unavailable\n")
    assert PARTY_NO_LONGER_EXISTS_ERROR in deleted_text
    _assert_non_pinging_view_edit(deleted_ix.edit_original_response, deleted_view)
    deleted_ix.followup.send.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)

    # Calling on_timeout after deletion does not overwrite deleted layout.
    deleted_card_ix = _make_interaction()
    deleted_view.interaction = deleted_card_ix  # type: ignore[assignment]
    await deleted_view.on_timeout()
    assert _collect_text(deleted_view.container).startswith("## Party Unavailable\n")
    _assert_non_pinging_view_edit(deleted_card_ix.edit_original_response, deleted_view)

    # 2. PERMISSION_DENIED (demoted while open) resets select, disables controls, stops view, renders closed note.
    demoted_view = PartyChannelEditView(view_ctx=ViewContext(author_id=100), party=party)
    demoted_view.channel_select._values = [SimpleNamespace(id=777, guild_id=1, type=discord.ChannelType.text)]  # type: ignore[assignment]
    monkeypatch.setattr(
        channel_module,
        "update_party_channel",
        AsyncMock(side_effect=PartyError.permission_denied(action="channel", alias="zak")),
    )
    demoted_ix = _make_interaction()
    await demoted_view.channel_select.callback(demoted_ix)  # type: ignore[arg-type]
    assert demoted_view.is_finished() is True
    assert demoted_view.channel_select.disabled is True
    assert demoted_view.clear_button.disabled is True
    assert demoted_view.done_button.disabled is True
    assert [dv.id for dv in demoted_view.channel_select.default_values] == [555]
    demoted_text = _collect_text(demoted_view.container)
    assert demoted_text.startswith("## [zak] Zakum Run (Closed)\n")
    assert "Only a party leader or a server admin can manage the channel for `zak`." in demoted_text
    assert "Use the selector below" not in demoted_text
    _assert_non_pinging_view_edit(demoted_ix.edit_original_response, demoted_view)
    demoted_ix.followup.send.assert_awaited_once()
    assert "Only a party leader or a server admin" in demoted_ix.followup.send.call_args.args[0]
    assert demoted_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # 3. Done button closes editor, hides hint, disables controls, and edits message.
    done_view = PartyChannelEditView(view_ctx=ViewContext(author_id=100), party=party)
    done_ix = _make_interaction()
    await done_view.done_button.callback(done_ix)  # type: ignore[arg-type]
    assert done_view.is_finished() is True
    assert done_view.channel_select.disabled is True
    assert done_view.clear_button.disabled is True
    assert done_view.done_button.disabled is True
    done_text = _collect_text(done_view.container)
    assert done_text.startswith("## [zak] Zakum Run (Closed)\nFinished editing party channel.")
    assert "Use the selector below" not in done_text
    assert "**Attached Channel**\n<#555>" in done_text
    _assert_non_pinging_view_edit(done_ix.response.edit_message, done_view)

    # 4. Timeout disables controls, renders (Timed Out) with hint hidden, and edits retained ephemeral interaction.
    timeout_ix = _make_interaction()
    timeout_view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        interaction=timeout_ix,  # type: ignore[arg-type]
    )
    timeout_view.message = SimpleNamespace(id=321, edit=AsyncMock())  # type: ignore[assignment]
    await timeout_view.on_timeout()
    assert timeout_view.channel_select.disabled is True
    assert timeout_view.clear_button.disabled is True
    assert timeout_view.done_button.disabled is True
    timeout_text = _collect_text(timeout_view.container)
    assert timeout_text.startswith("## [zak] Zakum Run (Timed Out)\n")
    assert "Use the selector below" not in timeout_text
    assert "**Attached Channel**\n<#555>" in timeout_text
    timeout_view.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(timeout_ix.edit_original_response, timeout_view)

    # Ephemeral timeout tolerates NotFound and missing interaction.
    gone_ix = _make_interaction()
    gone_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    gone_view = PartyChannelEditView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        interaction=gone_ix,  # type: ignore[arg-type]
    )
    await gone_view.on_timeout()
    _assert_non_pinging_view_edit(gone_ix.edit_original_response, gone_view)

    no_ix_view = PartyChannelEditView(view_ctx=ViewContext(author_id=100), party=party)
    no_ix_view.message = SimpleNamespace(id=322, edit=AsyncMock())  # type: ignore[assignment]
    await no_ix_view.on_timeout()
    no_ix_view.message.edit.assert_not_awaited()
