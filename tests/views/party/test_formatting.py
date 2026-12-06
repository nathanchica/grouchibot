from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.models import Party, PartyMember
from db.parties.types import PartyInfoSummary, PartyListEntry, PartyListPage, PartyMembersPage
from services.party.actions import (
    AddPartyMembersOutcome,
    DemotePartyLeadersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
    UpdatePartySelfResult,
)
from services.party.errors import (
    AlreadyPartyMemberError,
    InvalidPartyAliasError,
    InvalidPartyBioError,
    InvalidPartyDescriptionError,
    InvalidPartyDurationError,
    InvalidPartyNameError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyGuildOnlyError,
    PartyLeaderCapacityReachedError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyParseError,
    PartyPermissionError,
    PartyTargetNotMemberError,
    PartyTemporaryLeaderError,
    PrivatePartyJoinError,
)
from utils.constants import GUILD_ONLY_ERROR
from views.party.formatting import (
    LEADERLESS_PARTY_NOTICE,
    MAX_PARTY_MEMBER_NAME_LENGTH,
    PARTY_BECAME_LEADERLESS_NOTICE,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PRIVATE_EMPTY_PARTY_NOTICE,
    build_party_notice_embed,
    format_party_access_label,
    format_party_category_label,
    format_party_created_message,
    format_party_deleted_message,
    format_party_display_update_failed_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_info_header,
    format_party_info_leaders,
    format_party_joined_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_list_body,
    format_party_list_row,
    format_party_member_name,
    format_party_member_removed_message,
    format_party_member_row,
    format_party_members_added_message,
    format_party_members_roster,
    format_party_pagination_footer,
    format_party_profile_link,
    format_party_role_warnings,
    format_party_self_body,
    format_party_self_details,
    format_party_self_header,
    format_party_self_passport_header,
    format_party_self_updated_note,
    format_party_title,
)


def _make_party(**overrides: Any) -> Party:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    leader_member = PartyMember(user_id="100", joined_at=now, bio="Bishop Lv 265")
    data: dict[str, Any] = {
        "_id": ObjectId(),
        "server_id": "1",
        "name": "Zakum Run",
        "alias": "zak",
        "category": PartyCategory.BOSS,
        "access": PartyAccess.PUBLIC,
        "description": "Bring all-cures",
        "leader_ids": ["100"],
        "members": [leader_member],
        "created_by": "100",
        "created_at": now,
        "updated_at": now,
    }
    data.update(overrides)
    return Party(**data)


def test_category_access_and_member_name_formatting() -> None:
    assert format_party_category_label(category=PartyCategory.BOSS) == "Boss"
    assert format_party_category_label(category=PartyCategory.SERIES) == "Series"
    assert format_party_access_label(access=PartyAccess.PUBLIC) == "Public"
    assert format_party_access_label(access=PartyAccess.PRIVATE) == "Invite-only"

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_party_member_name(user_id="100", max_length=0)

    assert format_party_member_name(user_id="100", display_name="Alice") == "Alice"
    assert format_party_member_name(user_id="100", display_name="   ") == "User 100"
    assert format_party_member_name(user_id="100", display_name="A" * 25) == f"{'A' * 15}…"
    assert format_party_member_name(user_id="100", display_name="Alice", max_length=1) == "…"
    assert format_party_profile_link(user_id="100", display_name="Alice") == "[Alice](https://discord.com/users/100)"

    escaped_stars = format_party_member_name(user_id="100", display_name="*" * 30)
    assert len(escaped_stars) <= MAX_PARTY_MEMBER_NAME_LENGTH
    assert "\\*" in escaped_stars


def test_member_row_header_leaders_roster_list_and_self_formatting() -> None:
    joined = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    perm_leader = PartyMember(user_id="100", joined_at=joined, bio="[Click](https://x.test)")
    temp_member = PartyMember(
        user_id="200",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=joined,
        expires_at=expires,
    )

    leader_row = format_party_member_row(
        member=perm_leader,
        leader_ids=("100",),
        display_names={"100": "Alice"},
    )
    assert leader_row == "• [Alice](https://discord.com/users/100) (Leader): \\[Click\\](https://x.test)"

    leader_no_bio_row = format_party_member_row(
        member=PartyMember(user_id="100", joined_at=joined),
        leader_ids=("100",),
        display_names={"100": "Nate"},
    )
    assert leader_no_bio_row == "• [Nate](https://discord.com/users/100) (Leader)"

    temp_row = format_party_member_row(
        member=temp_member,
        leader_ids=("100",),
        display_names={"200": "Bob"},
    )
    assert temp_row == "• [Bob](https://discord.com/users/200)"

    member_bio_row = format_party_member_row(
        member=PartyMember(
            user_id="200",
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=joined,
            expires_at=expires,
            bio="Tank",
        ),
        leader_ids=("100",),
        display_names={"200": "Bob"},
    )
    assert member_bio_row == "• [Bob](https://discord.com/users/200): Tank"

    summary = PartyInfoSummary(
        party_id=ObjectId(),
        server_id="1",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Bring potions",
        leader_ids=("100",),
        member_count=2,
    )
    assert (
        format_party_info_header(party=summary)
        == "## [zak] Zakum Run `Boss`\n-# 2 members *(Invite-only)*\n\nBring potions"
    )
    assert (
        format_party_info_leaders(leader_ids=("100",), display_names={"100": "Alice"})
        == "### Leaders\n• [Alice](https://discord.com/users/100)"
    )
    assert format_party_info_leaders(leader_ids=()) == f"### Leaders\n{LEADERLESS_PARTY_NOTICE}"

    page = PartyMembersPage(
        party_id=summary.party_id,
        server_id="1",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Bring potions",
        leader_ids=("100",),
        members=(perm_leader, temp_member),
        page=0,
        page_size=15,
        total_count=2,
        total_pages=1,
    )
    assert (
        format_party_info_header(party=page)
        == "## [zak] Zakum Run `Boss`\n-# 2 members *(Invite-only)*\n\nBring potions"
    )

    # Role pill appears to the left of member count when present (or known_role_id matches) and hides when deleted.
    role_summary = replace(summary, role_id="555")
    guild_with_role = SimpleNamespace(get_role=MagicMock(return_value=SimpleNamespace(id=555)))
    assert (
        format_party_info_header(party=role_summary, guild=guild_with_role)  # type: ignore[arg-type]
        == "## [zak] Zakum Run `Boss`\n-# <@&555> • 2 members *(Invite-only)*\n\nBring potions"
    )
    guild_missing_role = SimpleNamespace(get_role=MagicMock(return_value=None))
    assert (
        format_party_info_header(party=role_summary, guild=guild_missing_role)  # type: ignore[arg-type]
        == "## [zak] Zakum Run `Boss`\n-# 2 members *(Invite-only)*\n\nBring potions"
    )
    assert (
        format_party_info_header(
            party=replace(role_summary, access=PartyAccess.PUBLIC, description=None, member_count=1),
            guild=guild_missing_role,  # type: ignore[arg-type]
            known_role_id="555",
        )
        == "## [zak] Zakum Run `Boss`\n-# <@&555> • 1 member"
    )

    roster = format_party_members_roster(page=page, display_names={"100": "Alice", "200": "Bob"})
    assert roster.startswith("### Members\n")
    assert "[Alice](https://discord.com/users/100) (Leader): \\[Click\\](https://x.test)" in roster
    assert "• [Bob](https://discord.com/users/200)" in roster
    assert "**Leader**" not in roster
    assert "Permanent" not in roster
    assert "Temp" not in roster

    empty_page = PartyMembersPage(
        party_id=ObjectId(),
        server_id="1",
        name="Empty",
        alias="emp",
        category=PartyCategory.OTHER,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(),
        members=(),
        page=0,
        page_size=15,
        total_count=0,
        total_pages=1,
    )
    assert format_party_info_header(party=empty_page) == "## [emp] Empty `Other`\n-# 0 members"
    assert (
        format_party_info_header(party=replace(empty_page, alias="__foo__", total_count=1))
        == "## [\\_\\_foo\\_\\_] Empty `Other`\n-# 1 member"
    )
    assert format_party_members_roster(page=empty_page) == "### Members\n*No active members in this party.*"

    assert (
        format_party_pagination_footer(page=1, total_pages=3, total_count=55, singular="member", plural="members")
        == "-# Page 2 of 3 • 55 members"
    )
    assert (
        format_party_pagination_footer(page=0, total_pages=1, total_count=1, singular="party", plural="parties")
        == "-# 1 party"
    )

    empty_list = PartyListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1)
    assert format_party_list_body(list_page=empty_list) == "No parties have been created in this server yet."
    assert (
        format_party_list_body(list_page=empty_list, has_active_filters=True)
        == "No parties match the selected filters."
    )

    entries = (
        PartyListEntry(
            party_id=ObjectId(),
            server_id="1",
            name="Alpha Grinding",
            alias="alpha",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PUBLIC,
            member_count=1,
            leader_ids=("100",),
        ),
        PartyListEntry(
            party_id=ObjectId(),
            server_id="1",
            name="Secret Boss",
            alias="sec",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            member_count=4,
            leader_ids=("200",),
        ),
    )
    assert format_party_list_row(entry=entries[0]) == "• [alpha] **Alpha Grinding**  `Training`"
    assert format_party_list_row(entry=entries[1]) == "• [sec] **Secret Boss**  *(Invite-only)* `Boss`"
    assert (
        format_party_list_row(
            entry=PartyListEntry(
                party_id=ObjectId(),
                server_id="1",
                name="Underscore Party",
                alias="__foo__",
                category=PartyCategory.OTHER,
                access=PartyAccess.PUBLIC,
                member_count=1,
                leader_ids=("100",),
            )
        )
        == "• [\\_\\_foo\\_\\_] **Underscore Party**  `Other`"
    )
    list_body = format_party_list_body(
        list_page=PartyListPage(entries=entries, page=0, page_size=25, total_count=2, total_pages=1)
    )
    assert list_body == "• [alpha] **Alpha Grinding**  `Training`\n• [sec] **Secret Boss**  *(Invite-only)* `Boss`"

    assert format_party_title(alias="__zak__", name="Zakum *Run* [1]") == "## [\\_\\_zak\\_\\_] Zakum \\*Run\\* \\[1\\]"

    party_with_temp = _make_party(leader_ids=[], members=[temp_member])
    self_info = PartySelfInfoResult(party=party_with_temp, member=temp_member, is_leader=True)
    assert format_party_self_header(party=party_with_temp, note="Saved!") == "## [zak] Zakum Run\nSaved!"
    assert (
        format_party_self_passport_header(user_id="200", display_name="Bob_Test")
        == f"### [Bob\\_Test](https://discord.com/users/200){'\u2003' * 12}\u200b"
    )
    assert (
        format_party_self_passport_header(user_id="200", display_name="A" * 40)
        == f"### [{'A' * 31}…](https://discord.com/users/200)"
    )
    details = format_party_self_details(self_info=self_info)
    assert "- **Role:** **Leader**" in details
    assert "- **Membership:** Temporary" in details
    assert "- **Expires:**" in details
    assert f"- **Joined:** <t:{int(joined.timestamp())}:D>" in details
    assert "- **Bio:** *Not set*" in details

    self_body = format_party_self_body(
        self_info=self_info,
        display_name="Bob",
        note="Saved!",
    )
    assert self_body.startswith(
        f"## [zak] Zakum Run\nSaved!\n### [Bob](https://discord.com/users/200){'\u2003' * 14}\u200b\n"
    )
    assert "- **Role:** **Leader**" in self_body
    assert "- **Membership:** Temporary" in self_body
    assert "- **Expires:**" in self_body
    assert "- **Bio:** *Not set*" in self_body


def test_action_confirmation_and_notice_embed_formatters() -> None:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 12, 30, tzinfo=UTC)
    party = _make_party()
    temp_member = PartyMember(
        user_id="200",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=now,
        expires_at=expires,
        bio="Tank",
    )

    join_msg = format_party_joined_message(
        result=JoinPartyResult(party=party, member=temp_member),
        actor_id="200",
    )
    assert "<@200> joined **Zakum Run** (`zak`) as a **temporary** member" in join_msg
    assert "**Bio:** Tank" in join_msg

    created_msg = format_party_created_message(party=_make_party(name="Boss *Run* [1]"))
    assert created_msg == "Created party **Boss \\*Run\\* \\[1\\]** (`zak`)."
    assert (
        format_party_display_update_failed_message(confirmation=created_msg)
        == f"{created_msg}\nThe change succeeded, but the display could not be updated."
    )
    assert (
        format_party_display_update_failed_message(confirmation="No changes were made.", changed=False)
        == "No changes were made.\nThe display could not be updated."
    )

    renamed = _make_party(alias="zkm", access=PartyAccess.PRIVATE)
    edit_msg = format_party_edited_message(result=EditPartyResult(previous=party, party=renamed))
    assert "(renamed from `zak`)" in edit_msg
    assert "Invite-only" in edit_msg

    perm_member = PartyMember(user_id="100", joined_at=now, bio="New bio")
    assert (
        format_party_self_updated_note(
            result=UpdatePartySelfResult(party=party, member=perm_member, upgraded=True, bio_changed=True, changed=True)
        )
        == "Upgraded your membership to **Permanent** and updated your bio."
    )
    assert (
        format_party_self_updated_note(
            result=UpdatePartySelfResult(
                party=party, member=perm_member, upgraded=True, bio_changed=False, changed=True
            )
        )
        == "Upgraded your membership to **Permanent**."
    )
    assert (
        format_party_self_updated_note(
            result=UpdatePartySelfResult(
                party=party, member=perm_member, upgraded=False, bio_changed=True, changed=True
            )
        )
        == "Updated your bio."
    )
    assert (
        format_party_self_updated_note(
            result=UpdatePartySelfResult(
                party=party, member=perm_member, upgraded=False, bio_changed=False, changed=False
            )
        )
        == "No changes were made."
    )

    empty_private = _make_party(access=PartyAccess.PRIVATE, leader_ids=[], members=[])
    leave_msg = format_party_left_message(
        result=LeavePartyResult(
            party=empty_private,
            was_leader=True,
            became_leaderless=True,
            became_empty=True,
            is_private=True,
        ),
        actor_id="100",
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in leave_msg

    leave_leaderless = format_party_left_message(
        result=LeavePartyResult(
            party=party,
            was_leader=True,
            became_leaderless=True,
            became_empty=False,
            is_private=False,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE in leave_leaderless

    all_skipped = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(),
            skipped_user_ids=("100",),
        )
    )
    assert all_skipped == "<@100> is already in **Zakum Run** (`zak`)."

    partial_added = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=("200", "300"),
            skipped_user_ids=("100",),
        )
    )
    assert "<@200> and <@300>" in partial_added
    assert "Skipped already-joined: <@100>." in partial_added

    removed_msg = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=empty_private,
            removed_user_id="100",
            self_removed=False,
            was_leader=True,
            became_leaderless=True,
            became_empty=True,
            is_private=True,
        )
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in removed_msg

    removed_leaderless = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=party,
            removed_user_id="100",
            self_removed=False,
            was_leader=True,
            became_leaderless=True,
            became_empty=False,
            is_private=False,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE in removed_leaderless

    assert "already party leader(s)" in format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(party=party, promoted_user_ids=(), skipped_leader_ids=("100",))
    )
    promoted_msg = format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(
            party=party,
            promoted_user_ids=("200", "300"),
            skipped_leader_ids=("100",),
        )
    )
    assert "Promoted <@200> and <@300> to leader" in promoted_msg
    assert "(Already leader(s): <@100>.)" in promoted_msg

    assert "not currently party leader(s)" in format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=(),
            skipped_non_leader_ids=("200",),
            became_leaderless=False,
        )
    )
    demoted_msg = format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=("100",),
            skipped_non_leader_ids=("200",),
            became_leaderless=True,
        )
    )
    assert "Demoted <@100> from leader" in demoted_msg
    assert "(Not leader(s): <@200>.)" in demoted_msg
    assert PARTY_BECAME_LEADERLESS_NOTICE in demoted_msg

    assert format_party_deleted_message(party=party) == "Party **Zakum Run** (`zak`) was deleted."

    assert format_party_role_warnings(warnings=()) is None
    formatted_warnings = format_party_role_warnings(
        warnings=("role_missing", "divider_role_missing", "role_missing"),
    )
    assert formatted_warnings == (
        "⚠️ This party's Discord role no longer exists in the server.\n"
        "⚠️ Created the party role at the default position because the configured party divider role no longer exists."
    )
    all_warning_codes = (
        "role_create_missing_permissions",
        "role_create_failed",
        "divider_role_missing",
        "divider_role_above_bot",
        "role_position_failed",
        "role_assign_missing_permissions",
        "role_assign_failed",
        "role_unassign_missing_permissions",
        "role_unassign_failed",
        "expired_role_unassign_missing_permissions",
        "expired_role_unassign_failed",
        "role_rename_missing_permissions",
        "role_rename_failed",
        "role_delete_missing_permissions",
        "role_delete_failed",
        "role_missing",
    )
    all_formatted = format_party_role_warnings(warnings=all_warning_codes)
    assert all_formatted is not None
    assert len(all_formatted.splitlines()) == len(all_warning_codes)

    assert "Manage Roles" in format_party_created_message(
        party=party,
        role_warnings=("role_create_missing_permissions",),
    )
    assert "role no longer exists" in format_party_joined_message(
        result=JoinPartyResult(party=party, member=temp_member, role_warnings=("role_missing",)),
    )
    assert "role no longer exists" in format_party_edited_message(
        result=EditPartyResult(previous=party, party=renamed, role_warnings=("role_missing",)),
    )
    assert "expired temporary member(s)" in format_party_self_updated_note(
        result=UpdatePartySelfResult(
            party=party,
            member=perm_member,
            upgraded=False,
            bio_changed=True,
            changed=True,
            role_warnings=("expired_role_unassign_failed",),
        )
    )
    assert "Could not remove the party role" in format_party_left_message(
        result=LeavePartyResult(
            party=party,
            was_leader=False,
            became_leaderless=False,
            became_empty=False,
            is_private=False,
            role_warnings=("role_unassign_failed",),
        )
    )
    assert "Could not assign the party role" in format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=("200",),
            skipped_user_ids=(),
            role_warnings=("role_assign_failed",),
        )
    )
    assert "expired temporary member(s)" in format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(),
            skipped_user_ids=("100",),
            role_warnings=("expired_role_unassign_missing_permissions",),
        )
    )
    assert "Could not remove the party role" in format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=party,
            removed_user_id="200",
            self_removed=False,
            was_leader=False,
            became_leaderless=False,
            became_empty=False,
            is_private=False,
            role_warnings=("role_unassign_missing_permissions",),
        )
    )
    assert "expired temporary member(s)" in format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(
            party=party,
            promoted_user_ids=(),
            skipped_leader_ids=("100",),
            role_warnings=("expired_role_unassign_failed",),
        )
    )
    assert "expired temporary member(s)" in format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=("100",),
            skipped_non_leader_ids=(),
            became_leaderless=True,
            role_warnings=("expired_role_unassign_missing_permissions",),
        )
    )
    assert "Could not delete the party role" in format_party_deleted_message(
        party=party,
        role_warnings=("role_delete_failed",),
    )

    embed = build_party_notice_embed(description="Done", embed_color=0x123456, title="Success")
    assert embed.title == "Success"
    assert embed.description == "Done"
    assert embed.color.value == 0x123456


@pytest.mark.parametrize(
    ("error", "expected_substring"),
    [
        (PartyGuildOnlyError(), GUILD_ONLY_ERROR),
        (InvalidPartyNameError(reason="missing"), "cannot be empty"),
        (InvalidPartyNameError(reason="too_long"), "50 characters or fewer"),
        (InvalidPartyAliasError(reason="missing"), "provide a party alias"),
        (InvalidPartyAliasError(reason="invalid_format", alias="bad!"), "Invalid party alias `bad!`"),
        (InvalidPartyAliasError(reason="reserved", alias="create"), "`create` is a reserved"),
        (InvalidPartyDescriptionError(), "50 characters or fewer"),
        (InvalidPartyBioError(), "50 characters or fewer"),
        (InvalidPartyDurationError(reason="missing"), "specify a temporary duration"),
        (InvalidPartyDurationError(reason="missing_unit", raw_value="30"), "include a time unit with `30`"),
        (InvalidPartyDurationError(reason="unparseable", raw_value="abc"), "Could not understand duration `abc`"),
        (InvalidPartyDurationError(reason="non_positive"), "greater than zero"),
        (InvalidPartyDurationError(reason="too_short"), "at least 1 minute"),
        (InvalidPartyDurationError(reason="too_long"), "cannot exceed 5 years"),
        (PartyParseError(reason="missing_alias", action="join"), "Usage: `party join <alias>`"),
        (PartyParseError(reason="alias_first_usage", action="add"), "Usage: `party <alias> add @user...`"),
        (PartyParseError(reason="alias_first_usage", action="remove", token="kick"), "party <alias> kick @user"),
        (PartyParseError(reason="alias_first_usage", action="promote"), "Usage: `party <alias> promote @user...`"),
        (PartyParseError(reason="alias_first_usage", action="demote"), "Usage: `party <alias> demote @user...`"),
        (PartyParseError(reason="alias_first_usage", action="edit"), "Usage: `party <alias> edit`"),
        (PartyParseError(reason="unexpected_args", action="edit", alias="zak"), "Usage: `party zak edit`"),
        (PartyParseError(reason="unexpected_args", action="join"), "Usage: `party join <alias>`"),
        (PartyParseError(reason="unexpected_args", action="list"), "Usage: `party list`"),
        (PartyParseError(reason="unknown_action", alias="zak", token="dance"), "Unknown party action `dance`"),
        (PartyParseError(reason="missing_targets", action="add", alias="zak"), "party zak add @user..."),
        (PartyParseError(reason="missing_targets", action="promote", alias="zak"), "party zak promote @user..."),
        (PartyParseError(reason="multiple_targets", action="remove", alias="zak"), "mention only one user"),
        (PartyParseError(reason="too_many_targets", action="add", max_targets=1000), "up to 1000 users"),
        (PartyParseError(reason="too_many_targets", action="promote", max_targets=25), "only promote up to 25 users"),
        (PartyParseError(reason="role_target", action="add"), "cannot add a role"),
        (PartyParseError(reason="mass_mention_target", action="remove"), "`@everyone` or `@here`"),
        (PartyParseError(reason="invalid_target_usage", action="add", alias="zak"), "Only `@user` mentions"),
        (PartyParseError(reason="invalid_target_usage", action="remove", alias="zak"), "Only a single `@user` mention"),
        (PartyMemberNotFoundError(user_id=999), "<@999>"),
        (PartyBotTargetError(action="add", is_system=False), "a bot"),
        (PartyBotTargetError(action="add", is_system=True), "a system account"),
        (PartyNotFoundError(alias="zak"), "Could not find a party with alias `zak`"),
        (PartyNotFoundError(party_id="abc"), PARTY_NO_LONGER_EXISTS_ERROR),
        (PartyAlreadyExistsError(alias="zak"), "already exists"),
        (PartyPermissionError(action="edit", alias="zak", is_leaderless=True), "currently has no leaders"),
        (PartyPermissionError(action="edit", alias="zak"), "Only a party leader or a server admin can edit `zak`"),
        (PrivatePartyJoinError(alias="zak"), "is private"),
        (AlreadyPartyMemberError(alias="zak", user_id="100"), "already a member of `zak`"),
        (NotPartyMemberError(alias="zak", user_id="100"), "not a member of `zak`"),
        (PartyTargetNotMemberError(alias="zak", user_id="200", action="promote"), "must already be a member"),
        (PartyTargetNotMemberError(alias="zak", user_ids=["200", "300"], action="demote"), "<@200> and <@300> are not"),
        (PartyTargetNotMemberError(alias="zak", user_id="200", action="remove"), "<@200> is not a member"),
        (PartyTemporaryLeaderError(alias="zak", user_ids=["200"]), "temporary member cannot lead a party"),
        (PartyCapacityReachedError(), "cannot exceed 1000 members"),
        (PartyLeaderCapacityReachedError(), "cannot exceed 25 leaders"),
    ],
)
def test_format_party_error_message_covers_all_domain_errors(
    error: Any,
    expected_substring: str,
) -> None:
    assert expected_substring in format_party_error_message(error=error)
