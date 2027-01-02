from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
from pydantic import ValidationError

from data.common.errors import DatabaseUnavailableError
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party
from domain.errors import AdminPermissionError
from services.common import BlockedRoleRestriction, TimeoutRestriction, UserRestriction
from services.context import GuildContext
from services.party.errors import PartyError
from services.party.types import (
    AddPartyMembersInput,
    AddPartyMembersOutcome,
    CreatePartyInput,
    CreatePartyResult,
    EditPartyInput,
    EditPartyResult,
    JoinPartyInput,
    JoinPartyResult,
    PartyByAlias,
    PartyById,
    UpdatePartySelfResult,
)
from tests.factories import make_party, make_party_member
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.duration import DurationErrorCode
from views import interaction_auth
from views.formatting import format_timeout_notice
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR
from views.party import modals as modals_module
from views.party.modals import (
    AddPartyMembersModal,
    CreatePartyModal,
    EditPartyModal,
    JoinPartyModal,
    PartySelfModal,
)


def _make_interaction(
    *,
    guild_id: int | None = 1,
    user_id: int = 100,
    message: object | None = None,
    response_done: bool = False,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = SimpleNamespace(id=user_id, display_name="Alice")
    is_done_mock = MagicMock(return_value=response_done)

    def _mark_done(**_kwargs: object) -> None:
        is_done_mock.configure_mock(return_value=True)

    response = SimpleNamespace(
        is_done=is_done_mock,
        defer=AsyncMock(side_effect=lambda **_k: _mark_done()),
        send_message=AsyncMock(side_effect=lambda *_a, **_k: _mark_done()),
        edit_message=AsyncMock(side_effect=lambda *_a, **_k: _mark_done()),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        guild_id=guild_id,
        user=user,
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
    )


def _assert_edited_ephemeral_notice(mock_edit: AsyncMock, expected_content: str) -> None:
    mock_edit.assert_awaited_once()
    assert mock_edit.await_args is not None
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["content"] == expected_content
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


def _make_party(*, alias: str = "zak", access: PartyAccess = PartyAccess.PRIVATE) -> Party:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(user_id=100, joined_at=curr_time, bio="Bishop")
    return make_party(
        id=uuid4(),
        server_id=1,
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.QUEST,
        access=access,
        description="Bring keys",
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
    return make_party(
        id=updates.pop("id", party.id),
        server_id=updates.pop("server_id", party.server_id),
        name=updates.pop("name", party.name),
        alias=updates.pop("alias", party.alias),
        category=updates.pop("category", party.category),
        access=updates.pop("access", party.access),
        description=updates.pop("description", party.description),
        role_id=updates.pop("role_id", party.role_id),
        created_by=updates.pop("created_by", party.created_by),
        leader_ids=updates.pop("leader_ids", party.leader_ids),
        members=members,
        created_at=updates.pop("created_at", party.created_at),
        updated_at=updates.pop("updated_at", party.updated_at),
    )


async def test_modal_timeout_and_guild_checks_block_timed_out_users_and_deduplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    create_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "create_server_party", create_mock)

    # 1. Active timeout and blocked role defer before restriction lookup and block both paths.
    events: list[str] = []

    async def _timeout_after_defer(**_kwargs: object) -> UserRestriction:
        events.append("restrict")
        return TimeoutRestriction(expires_at=expires_at)

    timeout_lookup = AsyncMock(side_effect=_timeout_after_defer)
    monkeypatch.setattr(interaction_auth, "check_user_restriction", timeout_lookup)

    modal = CreatePartyModal()
    timed_out_ix = _make_interaction(guild_id=1, user_id=100)
    timed_out_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (
            events.append("defer"),
            timed_out_ix.response.is_done.configure_mock(return_value=True),
        )
    )
    assert await modal.interaction_check(timed_out_ix) is False  # type: ignore[arg-type]
    assert events == ["defer", "restrict"]
    timed_out_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    timed_out_ix.response.send_message.assert_not_awaited()
    timed_out_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(timed_out_ix.edit_original_response, format_timeout_notice(expires_at=expires_at))

    direct_submit_ix = _make_interaction(guild_id=1, user_id=100)
    await modal.on_submit(direct_submit_ix)  # type: ignore[arg-type]
    create_mock.assert_not_awaited()
    direct_submit_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    direct_submit_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(
        direct_submit_ix.edit_original_response,
        format_timeout_notice(expires_at=expires_at),
    )

    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    blocked_ix = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(blocked_ix) is False  # type: ignore[arg-type]
    blocked_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    blocked_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(blocked_ix.edit_original_response, BOT_ACCESS_DENIED_ERROR)

    # 2. Guild-only check on DM modal submission fails synchronously before defer.
    dm_ix = _make_interaction(guild_id=None, user_id=100)
    await modal.on_submit(dm_ix)  # type: ignore[arg-type]
    dm_ix.response.defer.assert_not_awaited()
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # 3. Caller-only modal blocks mismatched author_id before defer, and deduplicates defer + lookup on valid submit.
    clear_events: list[str] = []

    async def _clear_after_defer(**_kwargs: object) -> None:
        clear_events.append("restrict")
        return None

    clear_lookup = AsyncMock(side_effect=_clear_after_defer)
    monkeypatch.setattr(interaction_auth, "check_user_restriction", clear_lookup)

    caller_modal = CreatePartyModal(author_id=100)
    wrong_caller_ix = _make_interaction(guild_id=1, user_id=999)
    assert await caller_modal.interaction_check(wrong_caller_ix) is False  # type: ignore[arg-type]
    wrong_caller_ix.response.defer.assert_not_awaited()
    wrong_caller_ix.response.send_message.assert_awaited_once_with(
        CALLER_ONLY_USER_CONTROL_ERROR,
        ephemeral=True,
    )

    party = _make_party()
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(return_value=CreatePartyResult(party=party)),
    )
    caller_modal.name_input._value = "Zakum Run"
    caller_modal.alias_input._value = "ZAK"
    caller_modal.category_select._values = ["quest"]

    valid_ix = _make_interaction(guild_id=1, user_id=100)
    valid_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (
            clear_events.append("defer"),
            valid_ix.response.is_done.configure_mock(return_value=True),
        )
    )
    assert await caller_modal.interaction_check(valid_ix) is True  # type: ignore[arg-type]
    await caller_modal.on_submit(valid_ix)  # type: ignore[arg-type]
    # Defer and timeout lookup ran once (defer before lookup) across interaction_check + on_submit.
    assert clear_events == ["defer", "restrict"]
    assert valid_ix.response.defer.await_count == 1
    assert clear_lookup.await_count == 1


async def test_create_and_edit_modals_serialize_5_labels_and_handle_submissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party(alias="zak", access=PartyAccess.PRIVATE)

    # CreatePartyModal has 5 Label items and requires category selection.
    on_created = AsyncMock()
    create_modal = CreatePartyModal(on_success=on_created)
    assert create_modal.title == "Create Party"
    assert create_modal.name_input.placeholder == "e.g. Kerning City Party Quest"
    assert create_modal.alias_input.placeholder == "e.g. kpq"
    assert [opt.description for opt in create_modal.access_radio.options] == [
        "Anyone in the server can join.",
        "Only party leaders or admins can add members.",
    ]
    payload = create_modal.to_components()
    assert len(payload) == 5
    assert [row["label"] for row in payload] == ["Name", "Alias", "Category", "Access", "Description"]

    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    missing_cat_ix = _make_interaction()
    await create_modal.on_submit(missing_cat_ix)  # type: ignore[arg-type]
    missing_cat_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    missing_cat_ix.delete_original_response.assert_awaited_once_with()
    missing_cat_ix.followup.send.assert_awaited_once_with(
        "Please select a party category.",
        ephemeral=True,
    )

    create_modal.name_input._value = "Zakum Run"
    create_modal.alias_input._value = "ZAK"
    create_modal.category_select._values = ["boss"]
    create_modal.access_radio._value = "private"
    create_modal.description_input._value = "Bring potions"

    # Domain error deletes public thinking placeholder and sends ephemeral notice without crashing.
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(side_effect=PartyError.already_exists(alias="zak")),
    )
    dup_ix = _make_interaction()
    await create_modal.on_submit(dup_ix)  # type: ignore[arg-type]
    dup_ix.delete_original_response.assert_awaited_once_with()
    assert "already exists" in dup_ix.followup.send.call_args.args[0]
    assert dup_ix.followup.send.call_args.kwargs["ephemeral"] is True
    on_created.assert_not_awaited()

    # Leaked non-PartyError falls through `except PartyError` to generic ephemeral error.
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(side_effect=AdminPermissionError()),
    )
    foreign_ix = _make_interaction()
    await create_modal.on_submit(foreign_ix)  # type: ignore[arg-type]
    foreign_ix.delete_original_response.assert_awaited_once_with()
    foreign_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    on_created.assert_not_awaited()

    # Successful create defers before service call and invokes on_success with deferred interaction.
    events: list[str] = []

    async def _create_after_defer(**kwargs: object) -> CreatePartyResult:
        events.append("create")
        return CreatePartyResult(party=party)

    create_service_mock = AsyncMock(side_effect=_create_after_defer)
    monkeypatch.setattr(modals_module, "create_server_party", create_service_mock)
    ok_ix = _make_interaction()
    ok_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (
            events.append("defer"),
            ok_ix.response.is_done.configure_mock(return_value=True),
        )
    )
    await create_modal.on_submit(ok_ix)  # type: ignore[arg-type]
    assert events == ["defer", "create"]
    ok_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    create_service_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=ok_ix.guild),
        creator=ok_ix.user,
        data=CreatePartyInput(
            name="Zakum Run",
            alias="ZAK",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            description="Bring potions",
        ),
    )
    on_created.assert_awaited_once_with(ok_ix, CreatePartyResult(party=party))
    ok_ix.delete_original_response.assert_not_awaited()

    # EditPartyModal pre-populates all 5 fields and handles external party deletion.
    on_edited = AsyncMock()
    on_deleted = AsyncMock()
    edit_modal = EditPartyModal(
        party=party,
        on_success=on_edited,
        on_party_deleted=on_deleted,
    )
    assert edit_modal.title == "[zak] Edit Party"
    assert edit_modal.name_input.value == "Zakum Run"
    assert edit_modal.alias_input.value == "zak"
    assert edit_modal.description_input.value == "Bring keys"
    assert any(opt.value == "quest" and opt.default for opt in edit_modal.category_select.options)
    assert any(opt.value == "private" and opt.default for opt in edit_modal.access_radio.options)

    updated_party = _copy_party(party, alias="zkm")
    edit_result = EditPartyResult(previous=party, party=updated_party)
    edit_service_mock = AsyncMock(return_value=edit_result)
    monkeypatch.setattr(modals_module, "edit_server_party", edit_service_mock)
    edit_modal.alias_input._value = "ZKM"

    edit_ix = _make_interaction()
    await edit_modal.on_submit(edit_ix)  # type: ignore[arg-type]
    edit_service_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=edit_ix.guild),
        actor=edit_ix.user,
        party_id=party.id,
        changes=EditPartyInput(
            name="Zakum Run",
            alias="ZKM",
            category=PartyCategory.QUEST,
            access=PartyAccess.PRIVATE,
            description="Bring keys",
        ),
    )
    on_edited.assert_awaited_once_with(edit_ix, edit_result)

    # External deletion (PartyError PARTY_NOT_FOUND without alias) triggers on_party_deleted on card (message=None).
    card_edit_modal = EditPartyModal(
        party=party,
        on_success=on_edited,
        on_party_deleted=on_deleted,
        response_mode="update_message",
    )
    monkeypatch.setattr(
        modals_module,
        "edit_server_party",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    gone_ix = _make_interaction()
    await card_edit_modal.on_submit(gone_ix)  # type: ignore[arg-type]
    gone_ix.response.defer.assert_awaited_once_with()
    gone_ix.delete_original_response.assert_not_awaited()
    on_deleted.assert_awaited_once_with(gone_ix)


async def test_join_and_self_modals_enforce_item_layouts_and_upgrade_only_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    party = _make_party()
    assert party.id is not None

    # JoinPartyModal has 3 Label items.
    on_joined = AsyncMock()
    join_modal = JoinPartyModal(
        party_id=party.id,
        party_alias="zak",
        on_success=on_joined,
    )
    assert join_modal.title == "[zak] Join Party"
    assert join_modal.bio_input.placeholder == "e.g. Cleric Lv 70 / Top-platform"
    assert len(join_modal.to_components()) == 3

    join_modal.membership_radio._value = "temporary"
    join_modal.duration_input._value = "bad"
    monkeypatch.setattr(
        modals_module,
        "join_server_party",
        AsyncMock(side_effect=PartyError.duration(code=DurationErrorCode.UNPARSEABLE, raw_value="bad")),
    )
    bad_join_ix = _make_interaction()
    await join_modal.on_submit(bad_join_ix)  # type: ignore[arg-type]
    bad_join_ix.delete_original_response.assert_awaited_once_with()
    assert "Could not understand duration `bad`" in bad_join_ix.followup.send.call_args.args[0]

    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    temp_member = make_party_member(
        user_id=200,
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=curr_time,
        expires_at=expires,
        bio="NL",
    )
    join_result = JoinPartyResult(party=party, member=temp_member)
    join_service_mock = AsyncMock(return_value=join_result)
    monkeypatch.setattr(modals_module, "join_server_party", join_service_mock)
    join_modal.duration_input._value = "1h"
    join_modal.bio_input._value = "NL"

    ok_join_ix = _make_interaction(user_id=200)
    await join_modal.on_submit(ok_join_ix)  # type: ignore[arg-type]
    join_service_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=ok_join_ix.guild),
        actor=ok_join_ix.user,
        party=PartyById(party.id),
        data=JoinPartyInput(
            membership_type=PartyMembershipType.TEMPORARY,
            raw_duration="1h",
            bio="NL",
        ),
    )
    on_joined.assert_awaited_once_with(ok_join_ix, join_result)

    # PartySelfModal: 1 item (Bio only) for permanent member; 2 items (Checkbox + Bio) for temporary member.
    perm_member = make_party_member(user_id=100, joined_at=curr_time, bio="Bishop")
    perm_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=perm_member,
    )
    assert perm_modal.title == "[zak] Edit My Info"
    assert perm_modal.upgrade_checkbox is None
    assert perm_modal.bio_input.placeholder == "e.g. Cleric Lv 70 / Top-platform"
    assert len(perm_modal.to_components()) == 1
    assert perm_modal.bio_label.description == "Optional note (max 50 chars)."

    temp_self_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=temp_member,
    )
    assert temp_self_modal.title == "[zak] Edit My Info"
    assert temp_self_modal.upgrade_checkbox is not None
    assert temp_self_modal.upgrade_label is not None
    assert temp_self_modal.upgrade_label.text == "Upgrade to permanent membership"
    assert temp_self_modal.upgrade_label.description is None
    assert len(temp_self_modal.to_components()) == 2
    temp_self_modal.upgrade_checkbox._value = True
    temp_self_modal.bio_input._value = "Shadower"

    self_result = UpdatePartySelfResult(
        party=party,
        member=make_party_member(user_id=200, joined_at=curr_time, bio="Shadower"),
        upgraded=True,
        bio_changed=True,
        changed=True,
    )
    update_self_mock = AsyncMock(return_value=self_result)
    monkeypatch.setattr(modals_module, "update_party_self_info", update_self_mock)
    self_ix = _make_interaction(user_id=200)
    await temp_self_modal.on_submit(self_ix)  # type: ignore[arg-type]
    self_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    self_ix.delete_original_response.assert_not_awaited()
    self_ix.followup.send.assert_not_awaited()
    update_self_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=self_ix.guild),
        actor=self_ix.user,
        party_id=party.id,
        bio="Shadower",
        upgrade_to_permanent=True,
    )
    assert "Upgraded your membership" in self_ix.edit_original_response.call_args.kwargs["content"]

    # Database error sanitizes to GENERIC_ERROR and replaces the ephemeral thinking response.
    monkeypatch.setattr(
        modals_module,
        "update_party_self_info",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    db_err_ix = _make_interaction(user_id=200)
    await temp_self_modal.on_submit(db_err_ix)  # type: ignore[arg-type]
    db_err_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    db_err_ix.delete_original_response.assert_not_awaited()
    db_err_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(db_err_ix.edit_original_response, GENERIC_ERROR)


async def test_modal_post_commit_on_success_failure_reports_saved_change_instead_of_retry_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    party = _make_party()
    assert party.id is not None
    http_err = discord.HTTPException(MagicMock(status=500, reason="Error"), "edit failed")

    # 1. CreatePartyModal: on_success failure reports created party + display-update failure (never GENERIC_ERROR).
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(return_value=CreatePartyResult(party=party)),
    )
    create_modal = CreatePartyModal(
        on_success=AsyncMock(side_effect=http_err),
    )
    create_modal.name_input._value = "Zakum Run"
    create_modal.alias_input._value = "zak"
    create_modal.category_select._values = ["quest"]
    create_ix = _make_interaction()
    await create_modal.on_submit(create_ix)  # type: ignore[arg-type]
    create_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    create_ix.delete_original_response.assert_awaited_once_with()
    create_ix.followup.send.assert_awaited_once_with(
        "Created party **Zakum Run** (`zak`).\nYour change went through, but I couldn't update the display.",
        ephemeral=True,
    )

    # CreatePartyModal without on_success defers ephemerally and replaces @original with escaped fallback confirmation.
    fallback_create_modal = CreatePartyModal(on_success=None)
    fallback_create_modal.name_input._value = "Zakum Run"
    fallback_create_modal.alias_input._value = "zak"
    fallback_create_modal.category_select._values = ["quest"]
    fallback_ix = _make_interaction()
    await fallback_create_modal.on_submit(fallback_ix)  # type: ignore[arg-type]
    fallback_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    fallback_ix.delete_original_response.assert_not_awaited()
    fallback_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(fallback_ix.edit_original_response, "Created party **Zakum Run** (`zak`).")

    # 2. EditPartyModal: post-commit PARTY_NOT_FOUND does NOT invoke on_party_deleted or report missing party.
    on_deleted = AsyncMock()
    monkeypatch.setattr(
        modals_module,
        "edit_server_party",
        AsyncMock(return_value=EditPartyResult(previous=party, party=party)),
    )
    edit_modal = EditPartyModal(
        party=party,
        on_success=AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
        on_party_deleted=on_deleted,
        response_mode="update_message",
    )
    edit_ix = _make_interaction()
    await edit_modal.on_submit(edit_ix)  # type: ignore[arg-type]
    edit_ix.response.defer.assert_awaited_once_with()
    edit_ix.delete_original_response.assert_not_awaited()
    on_deleted.assert_not_awaited()
    edit_msg = edit_ix.followup.send.call_args.args[0]
    assert "Updated party **Zakum Run** (`zak`)" in edit_msg
    assert "Your change went through, but I couldn't update the display." in edit_msg

    # 3. JoinPartyModal: post-commit failure after interaction response was already done uses followup.send.
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(user_id=200, joined_at=curr_time)
    monkeypatch.setattr(
        modals_module,
        "join_server_party",
        AsyncMock(return_value=JoinPartyResult(party=party, member=member)),
    )

    async def _fail_after_defer(interaction: discord.Interaction, _result: JoinPartyResult) -> None:
        assert interaction.response.is_done() is True
        raise http_err

    join_modal = JoinPartyModal(
        party_id=party.id,
        party_alias="zak",
        on_success=_fail_after_defer,
        response_mode="update_message",
    )
    join_ix = _make_interaction(user_id=200)
    await join_modal.on_submit(join_ix)  # type: ignore[arg-type]
    join_ix.response.defer.assert_awaited_once_with()
    join_ix.response.send_message.assert_not_awaited()
    join_ix.delete_original_response.assert_not_awaited()
    join_ix.followup.send.assert_awaited_once()
    join_msg = join_ix.followup.send.call_args.args[0]
    assert join_ix.followup.send.call_args.kwargs["ephemeral"] is True
    assert "Joined **Zakum Run** (`zak`) as a **permanent** member." in join_msg
    assert "Your change went through, but I couldn't update the display." in join_msg

    # 4. PartySelfModal: distinguishes changed=True vs changed=False in post-commit display failure notice.
    monkeypatch.setattr(
        modals_module,
        "update_party_self_info",
        AsyncMock(
            return_value=UpdatePartySelfResult(
                party=party,
                member=member,
                upgraded=False,
                bio_changed=False,
                changed=False,
            )
        ),
    )
    unchanged_self_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=member,
        on_success=AsyncMock(side_effect=http_err),
        response_mode="update_message",
    )
    unchanged_ix = _make_interaction(user_id=200)
    await unchanged_self_modal.on_submit(unchanged_ix)  # type: ignore[arg-type]
    unchanged_ix.response.defer.assert_awaited_once_with()
    unchanged_ix.delete_original_response.assert_not_awaited()
    unchanged_ix.followup.send.assert_awaited_once_with(
        "No changes were made.\nI couldn't update the display.",
        ephemeral=True,
    )


async def test_add_party_members_modal_layout_resolution_and_submission_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    party = _make_party()
    assert party.id is not None

    on_added = AsyncMock()
    on_deleted = AsyncMock()
    modal = AddPartyMembersModal(
        party_id=party.id,
        party_alias="zak",
        author_id=100,
        on_success=on_added,
        on_party_deleted=on_deleted,
    )
    assert modal.title == "[zak] Add Members"
    payload = modal.to_components()
    assert len(payload) == 3
    assert [row["label"] for row in payload] == ["Members", "Membership Type", "Temporary Duration"]
    assert payload[0]["description"] == "Up to 25 server members."
    members_component = payload[0]["component"]
    assert members_component["type"] == discord.ComponentType.user_select.value
    assert members_component["min_values"] == 1
    assert members_component["max_values"] == 25
    assert members_component["required"] is True

    # Empty selection sends ephemeral validation message without calling service.
    add_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "add_members_to_party", add_mock)
    empty_ix = _make_interaction(guild_id=1, user_id=100)
    await modal.on_submit(empty_ix)  # type: ignore[arg-type]
    empty_ix.delete_original_response.assert_awaited_once_with()
    empty_ix.followup.send.assert_awaited_once_with(
        "Select at least one member.",
        ephemeral=True,
    )
    add_mock.assert_not_awaited()

    # Simulate discord.py Modal._refresh populating UserSelect, RadioGroup, and TextInput.
    m1 = MagicMock(spec=discord.Member, id=201, bot=False, system=False)
    m2 = MagicMock(spec=discord.Member, id=202, bot=False, system=False)
    from discord.app_commands.namespace import ResolveKey

    user_type_val = discord.AppCommandOptionType.user.value
    refresh_ix = _make_interaction(guild_id=1, user_id=100)
    modal._refresh(
        refresh_ix,  # type: ignore[arg-type]
        cast(
            list[Any],
            [
                {
                    "type": 18,
                    "component": {
                        "type": 5,
                        "custom_id": modal.members_select.custom_id,
                        "values": ["201", "202"],
                    },
                },
                {
                    "type": 18,
                    "component": {
                        "type": 21,
                        "custom_id": modal.membership_radio.custom_id,
                        "value": "temporary",
                    },
                },
                {
                    "type": 18,
                    "component": {
                        "type": 4,
                        "custom_id": modal.duration_input.custom_id,
                        "value": "1h 30m",
                    },
                },
            ],
        ),
        {
            ResolveKey(id="201", type=user_type_val): m1,
            ResolveKey(id="202", type=user_type_val): m2,
        },
    )
    assert modal.members_select.values == [m1, m2]

    expires = datetime(2026, 5, 1, 13, 30, tzinfo=UTC)
    temp_outcome = AddPartyMembersOutcome(
        party=party,
        added_user_ids=(201, 202),
        skipped_user_ids=(),
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=expires,
    )
    add_service_mock = AsyncMock(return_value=temp_outcome)
    monkeypatch.setattr(modals_module, "add_members_to_party", add_service_mock)
    await modal.on_submit(refresh_ix)  # type: ignore[arg-type]
    add_service_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=refresh_ix.guild),
        actor=refresh_ix.user,
        party=PartyById(party.id),
        targets=[m1, m2],
        data=AddPartyMembersInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="1h 30m"),
    )
    on_added.assert_awaited_once_with(refresh_ix, temp_outcome)

    # Resolves fallback discord.User (via guild.get_member / fetch_member) and string IDs, and rejects bot/missing.
    fetched_member = MagicMock(spec=discord.Member, id=302, bot=False, system=False)
    cached_user = MagicMock(spec=discord.User, id=301, bot=False, system=False)
    bot_user = MagicMock(spec=discord.User, id=303, bot=True, system=False)
    missing_user = MagicMock(spec=discord.User, id=304, bot=False, system=False)

    guild_with_lookup = SimpleNamespace(
        id=1,
        get_member=MagicMock(side_effect=lambda uid: m1 if uid == 301 else None),
        fetch_member=AsyncMock(
            side_effect=lambda uid: (
                fetched_member
                if uid == 302
                else (_ for _ in ()).throw(discord.NotFound(MagicMock(status=404), "missing"))
            )
        ),
    )

    fallback_modal = AddPartyMembersModal(
        party_id=party.id,
        party_alias="zak",
        author_id=100,
        on_success=on_added,
        on_party_deleted=on_deleted,
    )
    fallback_ix = _make_interaction(guild_id=1, user_id=100)
    fallback_ix.guild = guild_with_lookup
    fallback_modal.members_select._values = [cached_user, "302"]
    fallback_modal.membership_radio._value = "permanent"
    fallback_modal.duration_input._value = "ignored"
    perm_outcome = AddPartyMembersOutcome(party=party, added_user_ids=(301, 302), skipped_user_ids=())
    add_perm_mock = AsyncMock(return_value=perm_outcome)
    monkeypatch.setattr(modals_module, "add_members_to_party", add_perm_mock)
    await fallback_modal.on_submit(fallback_ix)  # type: ignore[arg-type]
    assert add_perm_mock.await_args is not None
    assert add_perm_mock.await_args.kwargs["targets"] == [m1, fetched_member]
    assert add_perm_mock.await_args.kwargs["data"] == AddPartyMembersInput(
        membership_type=PartyMembershipType.PERMANENT,
        raw_duration="ignored",
    )

    # Bot discord.User raises PartyError.bot_target -> ephemeral notice.
    bot_ix = _make_interaction(guild_id=1, user_id=100)
    bot_ix.guild = guild_with_lookup
    fallback_modal.members_select._values = [bot_user]
    await fallback_modal.on_submit(bot_ix)  # type: ignore[arg-type]
    bot_ix.delete_original_response.assert_awaited_once_with()
    assert "cannot add a bot" in bot_ix.followup.send.call_args.args[0]

    # Missing user raises PartyError.member_not_found -> ephemeral notice.
    missing_user_ix = _make_interaction(guild_id=1, user_id=100)
    missing_user_ix.guild = guild_with_lookup
    fallback_modal.members_select._values = [missing_user]
    await fallback_modal.on_submit(missing_user_ix)  # type: ignore[arg-type]
    missing_user_ix.delete_original_response.assert_awaited_once_with()
    assert "<@304>" in missing_user_ix.followup.send.call_args.args[0]

    # External deletion (PartyError PARTY_NOT_FOUND without alias) triggers on_party_deleted on card modal.
    card_add_modal = AddPartyMembersModal(
        party_id=party.id,
        party_alias="zak",
        author_id=100,
        on_success=on_added,
        on_party_deleted=on_deleted,
        response_mode="update_message",
    )
    monkeypatch.setattr(
        modals_module,
        "add_members_to_party",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    gone_ix = _make_interaction(guild_id=1, user_id=100)
    card_add_modal.members_select._values = [m1]
    await card_add_modal.on_submit(gone_ix)  # type: ignore[arg-type]
    gone_ix.response.defer.assert_awaited_once_with()
    gone_ix.delete_original_response.assert_not_awaited()
    on_deleted.assert_awaited_once_with(gone_ix)

    # Post-commit failure distinguishes changed=True vs changed=False (all skipped).
    http_err = discord.HTTPException(MagicMock(status=500, reason="Error"), "edit failed")
    skipped_modal = AddPartyMembersModal(
        party_id=party.id,
        party_alias="zak",
        on_success=AsyncMock(side_effect=http_err),
    )
    skipped_modal.members_select._values = [m1]
    monkeypatch.setattr(
        modals_module,
        "add_members_to_party",
        AsyncMock(return_value=AddPartyMembersOutcome(party=party, added_user_ids=(), skipped_user_ids=(201,))),
    )
    skipped_ix = _make_interaction(guild_id=1, user_id=100)
    await skipped_modal.on_submit(skipped_ix)  # type: ignore[arg-type]
    skipped_ix.delete_original_response.assert_awaited_once_with()
    assert skipped_ix.followup.send.call_args.args[0] == (
        "<@201> is already in **Zakum Run** (`zak`).\nI couldn't update the display."
    )


async def test_modal_defer_edge_cases_abort_mutation_on_defer_failure_and_skip_double_defer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    party = _make_party()
    create_mock = AsyncMock(return_value=CreatePartyResult(party=party))
    monkeypatch.setattr(modals_module, "create_server_party", create_mock)

    # 1. If defer fails (e.g. 10062 Unknown interaction), restriction lookup and mutation do NOT run.
    restriction_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(interaction_auth, "check_user_restriction", restriction_mock)
    on_created = AsyncMock()
    modal = CreatePartyModal(on_success=on_created)
    modal.name_input._value = "Zakum Run"
    modal.alias_input._value = "zak"
    modal.category_select._values = ["quest"]

    expired_ix = _make_interaction()
    expired_ix.response.defer = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown"})
    )
    await modal.on_submit(expired_ix)  # type: ignore[arg-type]
    restriction_mock.assert_not_awaited()
    create_mock.assert_not_awaited()
    on_created.assert_not_awaited()

    # 2. Public thinking modal routes restriction failure and DB lookup failure through delete + ephemeral followup.
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    restricted_slash_ix = _make_interaction()
    assert await modal.interaction_check(restricted_slash_ix) is False  # type: ignore[arg-type]
    restricted_slash_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    restricted_slash_ix.delete_original_response.assert_awaited_once_with()
    restricted_slash_ix.followup.send.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    monkeypatch.setattr(
        interaction_auth,
        "check_user_restriction",
        AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    )
    db_restricted_ix = _make_interaction()
    await modal.on_submit(db_restricted_ix)  # type: ignore[arg-type]
    db_restricted_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    db_restricted_ix.delete_original_response.assert_awaited_once_with()
    db_restricted_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Component-opened modal (response_mode='update_message') defers as message update even when message=None.
    card_modal = CreatePartyModal(on_success=AsyncMock(), response_mode="update_message")
    card_modal.name_input._value = "Zakum Run"
    card_modal.alias_input._value = "zak"
    card_modal.category_select._values = ["quest"]
    card_restricted_ix = _make_interaction(message=None)
    assert await card_modal.interaction_check(card_restricted_ix) is False  # type: ignore[arg-type]
    card_restricted_ix.response.defer.assert_awaited_once_with()
    card_restricted_ix.delete_original_response.assert_not_awaited()
    card_restricted_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Standalone modal (on_success=None -> ephemeral_notice) edits @original on validation & domain errors.
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    standalone_modal = CreatePartyModal(on_success=None)
    missing_cat_standalone_ix = _make_interaction()
    await standalone_modal.on_submit(missing_cat_standalone_ix)  # type: ignore[arg-type]
    missing_cat_standalone_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    missing_cat_standalone_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(
        missing_cat_standalone_ix.edit_original_response,
        "Please select a party category.",
    )

    standalone_modal.name_input._value = "Zakum Run"
    standalone_modal.alias_input._value = "zak"
    standalone_modal.category_select._values = ["quest"]
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(side_effect=PartyError.already_exists(alias="zak")),
    )
    err_standalone_ix = _make_interaction()
    await standalone_modal.on_submit(err_standalone_ix)  # type: ignore[arg-type]
    err_standalone_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    err_standalone_ix.followup.send.assert_not_awaited()
    assert "already exists" in err_standalone_ix.edit_original_response.call_args.kwargs["content"]

    # Invalid response_mode configurations fail fast at construction.
    with pytest.raises(ValueError, match="requires an on_success callback"):
        CreatePartyModal(on_success=None, response_mode="public_message")
    with pytest.raises(ValueError, match="Unsupported modal response_mode"):
        CreatePartyModal(on_success=None, response_mode="bogus")  # type: ignore[arg-type]

    # 3. interaction_check + on_submit carries public-thinking flag into on_submit error cleanup.
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(side_effect=PartyError.already_exists(alias="zak")),
    )
    check_then_err_ix = _make_interaction()
    assert await modal.interaction_check(check_then_err_ix) is True  # type: ignore[arg-type]
    await modal.on_submit(check_then_err_ix)  # type: ignore[arg-type]
    check_then_err_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    check_then_err_ix.delete_original_response.assert_awaited_once_with()
    assert "already exists" in check_then_err_ix.followup.send.call_args.args[0]

    # 4. If interaction is already done before on_submit, defer is skipped without InteractionResponded.
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        create_mock,
    )
    pre_done_ix = _make_interaction(response_done=True)
    await modal.on_submit(pre_done_ix)  # type: ignore[arg-type]
    pre_done_ix.response.defer.assert_not_awaited()
    create_mock.assert_awaited_once()
    on_created.assert_awaited_once()

    # 5. Failing followup inside send_ephemeral_followup_notice is swallowed gracefully after post-commit error.
    http_err = discord.HTTPException(MagicMock(status=500, reason="Error"), "followup failed")
    failing_followup_modal = CreatePartyModal(on_success=AsyncMock(side_effect=http_err))
    failing_followup_modal.name_input._value = "Zakum Run"
    failing_followup_modal.alias_input._value = "zak"
    failing_followup_modal.category_select._values = ["quest"]
    broken_ix = _make_interaction()
    broken_ix.followup.send = AsyncMock(side_effect=http_err)
    await failing_followup_modal.on_submit(broken_ix)  # type: ignore[arg-type]
    broken_ix.delete_original_response.assert_awaited_once_with()
    broken_ix.followup.send.assert_awaited_once()


async def test_join_and_add_modals_support_party_ref_by_alias_and_self_modal_not_member_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
    party = _make_party(alias="zak")
    assert party.id is not None

    # 1. Both JoinPartyModal and AddPartyMembersModal validate party / party_id arguments.
    with pytest.raises(ValueError, match="Either party or party_id is required"):
        JoinPartyModal(party_alias="zak")
    with pytest.raises(ValueError, match="Pass either party or party_id, not both"):
        JoinPartyModal(party_id=party.id, party=PartyByAlias("zak"), party_alias="zak")
    with pytest.raises(ValueError, match="Either party or party_id is required"):
        AddPartyMembersModal(party_alias="zak")
    with pytest.raises(ValueError, match="Pass either party or party_id, not both"):
        AddPartyMembersModal(party_id=party.id, party=PartyByAlias("zak"), party_alias="zak")

    # 2. PartyByAlias forwards alias-based PartyRef on submit (party_id stays None).
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(user_id=200, joined_at=curr_time)
    join_mock = AsyncMock(return_value=JoinPartyResult(party=party, member=member))
    monkeypatch.setattr(modals_module, "join_server_party", join_mock)
    on_joined = AsyncMock()
    alias_join_modal = JoinPartyModal(
        party=PartyByAlias("zak"),
        party_alias="zak",
        on_success=on_joined,
        response_mode="public_message",
    )
    assert alias_join_modal.party_ref == PartyByAlias("zak")
    assert alias_join_modal.party_id is None
    join_ix = _make_interaction(user_id=200)
    await alias_join_modal.on_submit(join_ix)  # type: ignore[arg-type]
    join_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=join_ix.guild),
        actor=join_ix.user,
        party=PartyByAlias("zak"),
        data=JoinPartyInput(membership_type=PartyMembershipType.PERMANENT, raw_duration=None, bio=None),
    )
    on_joined.assert_awaited_once()

    m1 = MagicMock(spec=discord.Member, id=201, bot=False, system=False)
    add_outcome = AddPartyMembersOutcome(party=party, added_user_ids=(201,), skipped_user_ids=())
    add_mock = AsyncMock(return_value=add_outcome)
    monkeypatch.setattr(modals_module, "add_members_to_party", add_mock)
    on_added = AsyncMock()
    alias_add_modal = AddPartyMembersModal(
        party=PartyByAlias("zak"),
        party_alias="zak",
        on_success=on_added,
        response_mode="public_message",
    )
    assert alias_add_modal.party_ref == PartyByAlias("zak")
    assert alias_add_modal.party_id is None
    alias_add_modal.members_select._values = [m1]
    add_ix = _make_interaction(user_id=100)
    await alias_add_modal.on_submit(add_ix)  # type: ignore[arg-type]
    add_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=add_ix.guild),
        actor=add_ix.user,
        party=PartyByAlias("zak"),
        targets=[m1],
        data=AddPartyMembersInput(membership_type=PartyMembershipType.PERMANENT, raw_duration=None),
    )
    on_added.assert_awaited_once()

    # 3. PartySelfModal invokes on_not_member pre-commit (cleaning PUBLIC_THINKING if active),
    #    and never invokes on_not_member when on_success raises NOT_MEMBER post-commit.
    not_member_err = PartyError.not_member(alias="zak", user_id="100", action="self")
    on_not_member = AsyncMock()
    monkeypatch.setattr(modals_module, "update_party_self_info", AsyncMock(side_effect=not_member_err))

    card_self_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=member,
        on_success=AsyncMock(),
        on_not_member=on_not_member,
        response_mode="update_message",
    )
    card_ix = _make_interaction(user_id=100)
    await card_self_modal.on_submit(card_ix)  # type: ignore[arg-type]
    card_ix.delete_original_response.assert_not_awaited()
    on_not_member.assert_awaited_once_with(card_ix, not_member_err)

    on_not_member.reset_mock()
    pub_self_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=member,
        on_success=AsyncMock(),
        on_not_member=on_not_member,
        response_mode="public_message",
    )
    pub_ix = _make_interaction(user_id=100)
    await pub_self_modal.on_submit(pub_ix)  # type: ignore[arg-type]
    pub_ix.delete_original_response.assert_awaited_once_with()
    on_not_member.assert_awaited_once_with(pub_ix, not_member_err)

    # Post-commit NOT_MEMBER raised from on_success reports saved change instead of triggering on_not_member.
    on_not_member.reset_mock()
    monkeypatch.setattr(
        modals_module,
        "update_party_self_info",
        AsyncMock(
            return_value=UpdatePartySelfResult(
                party=party,
                member=member,
                upgraded=False,
                bio_changed=True,
                changed=True,
            )
        ),
    )
    post_commit_modal = PartySelfModal(
        party_id=party.id,
        party_alias="zak",
        member=member,
        on_success=AsyncMock(side_effect=not_member_err),
        on_not_member=on_not_member,
        response_mode="update_message",
    )
    post_ix = _make_interaction(user_id=100)
    await post_commit_modal.on_submit(post_ix)  # type: ignore[arg-type]
    on_not_member.assert_not_awaited()
    assert (
        "Updated your bio.\nYour change went through, but I couldn't update the display."
        in (post_ix.followup.send.call_args.args[0])
    )


async def test_party_modal_maps_pydantic_validation_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

    # 1. JoinPartyModal validates inputs end-to-end and rejects before calling join_server_party.
    join_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "join_server_party", join_mock)
    modal = JoinPartyModal(party=PartyByAlias("zak"), party_alias="zak")
    modal.membership_radio._value = "temporary"
    modal.duration_input._value = "30s"
    modal.bio_input._value = "x" * 60
    ix = _make_interaction(user_id=200)
    await modal.on_submit(ix)  # type: ignore[arg-type]
    join_mock.assert_not_awaited()
    ix.followup.send.assert_not_awaited()
    sent_message = ix.edit_original_response.await_args.kwargs["content"]
    assert sent_message.startswith("Please fix the following issues:\n")
    assert "• " in sent_message
    assert "at least 1 minute" in sent_message
    assert "50 characters" in sent_message
    assert ix.edit_original_response.await_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    # 2. CreatePartyModal collects name and alias errors before calling create_server_party.
    create_mock = AsyncMock()
    monkeypatch.setattr(modals_module, "create_server_party", create_mock)
    create_modal = CreatePartyModal(author_id=200)
    create_modal.name_input._value = "   "
    create_modal.alias_input._value = "create"
    create_modal.category_select._values = ["boss"]
    create_modal.access_radio._value = "public"
    create_ix = _make_interaction(user_id=200)
    await create_modal.on_submit(create_ix)  # type: ignore[arg-type]
    create_mock.assert_not_awaited()
    create_msg = create_ix.edit_original_response.await_args.kwargs["content"]
    assert create_msg.startswith("Please fix the following issues:\n")
    assert create_msg.count("• ") == 2

    # 3. PartySelfModal propagates ValidationError raised inside update_party_self_info.
    curr_time = datetime(2026, 12, 19, 0, 0, 0, tzinfo=UTC)
    member = make_party_member(user_id=200, joined_at=curr_time, bio="Bishop")
    self_modal = PartySelfModal(party_id=uuid4(), party_alias="zak", member=member, author_id=200)
    self_modal.bio_input._value = "b" * 60
    self_ix = _make_interaction(user_id=200)
    await self_modal.on_submit(self_ix)  # type: ignore[arg-type]
    self_msg = self_ix.edit_original_response.await_args.kwargs["content"]
    assert not self_msg.startswith("Please fix the following issues:\n")
    assert "50 characters" in self_msg

    # 4. Unexpected programmer-bug ValidationError falls back to GENERIC_ERROR.
    try:
        EditPartyInput(unexpected="field")  # type: ignore[call-arg]
    except ValidationError as exc:
        bug_err = exc
    else:
        raise AssertionError("Expected ValidationError")

    monkeypatch.setattr(modals_module, "join_server_party", AsyncMock(side_effect=bug_err))
    bug_modal = JoinPartyModal(party=PartyByAlias("zak"), party_alias="zak")
    bug_ix = _make_interaction(user_id=200)
    await bug_modal.on_submit(bug_ix)  # type: ignore[arg-type]
    bug_ix.followup.send.assert_not_awaited()
    _assert_edited_ephemeral_notice(bug_ix.edit_original_response, GENERIC_ERROR)
