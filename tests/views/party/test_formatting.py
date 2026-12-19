from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from data.classicrank.types import ClassicRankCharacter
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party, PartyMember
from data.party.types import PartyListEntry, PartyListPage, PartyMembersPage, PartySummary
from services.errors import (
    EMPTY_ERROR_CONTEXT,
    AdminPermissionError,
    CommonErrorCode,
    ServiceError,
)
from services.party.errors import PartyError, PartyErrorCode, PartyErrorContext
from services.party.types import (
    AddPartyMembersOutcome,
    AvailablePartyMemberEntry,
    DemotePartyLeadersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    MovePartyMemberOutcome,
    PartyAvailabilityResult,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
    UpdatePartyChannelResult,
    UpdatePartySelfResult,
)
from tests.factories import make_party, make_party_member
from utils.constants import GUILD_ONLY_ERROR
from utils.duration import DurationErrorCode
from views.party.formatting import (
    LEADERLESS_PARTY_NOTICE,
    MAX_PARTY_MEMBER_NAME_LENGTH,
    PARTY_BECAME_LEADERLESS_NOTICE,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PRIVATE_EMPTY_PARTY_NOTICE,
    build_party_notice_embed,
    format_availability_remaining_duration,
    format_party_access_label,
    format_party_availability_body,
    format_party_availability_entry,
    format_party_availability_header,
    format_party_category_label,
    format_party_channel_display,
    format_party_channel_updated_note,
    format_party_created_message,
    format_party_deleted_message,
    format_party_display_update_failed_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_info_channel,
    format_party_info_header,
    format_party_info_leaders,
    format_party_joined_message,
    format_party_leaders_demoted_message,
    format_party_leaders_promoted_message,
    format_party_left_message,
    format_party_list_body,
    format_party_list_row,
    format_party_member_moved_message,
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
    format_party_validation_errors,
)


def _make_party(**overrides: Any) -> Party:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    leader_member = make_party_member(user_id=100, joined_at=curr_time, bio="Bishop Lv 265")
    defaults: dict[str, Any] = {
        "server_id": 1,
        "name": "Zakum Run",
        "alias": "zak",
        "category": PartyCategory.BOSS,
        "access": PartyAccess.PUBLIC,
        "description": "Bring all-cures",
        "leader_ids": (100,),
        "members": (leader_member,),
        "created_by": 100,
        "created_at": curr_time,
        "updated_at": curr_time,
    }
    defaults.update(overrides)
    return make_party(**defaults)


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
    assert (
        format_party_profile_link(user_id="100", display_name="Alice | Bob")
        == "[Alice | Bob](https://discord.com/users/100)"
    )
    assert (
        format_party_profile_link(user_id="100", display_name="||secret||")
        == "[|\u200b|secret|\u200b|](https://discord.com/users/100)"
    )

    escaped_stars = format_party_member_name(user_id="100", display_name="*" * 30)
    assert len(escaped_stars) <= MAX_PARTY_MEMBER_NAME_LENGTH
    assert "\\*" in escaped_stars

    escaped_pipes = format_party_member_name(user_id="100", display_name="|" * 30)
    assert len(escaped_pipes) <= MAX_PARTY_MEMBER_NAME_LENGTH
    assert "||" not in escaped_pipes


def test_member_row_header_leaders_roster_list_and_self_formatting() -> None:
    joined = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    perm_leader = PartyMember(user_id=100, joined_at=joined, bio="[Click](https://x.test)")
    temp_member = PartyMember(
        user_id=200,
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=joined,
        expires_at=expires,
    )

    leader_row = format_party_member_row(
        member=perm_leader,
        leader_ids=(100,),
        display_names={"100": "Alice"},
    )
    assert leader_row == "• [Alice](https://discord.com/users/100) (Leader): \\[Click\\](https://x.test)"

    leader_no_bio_row = format_party_member_row(
        member=PartyMember(user_id=100, joined_at=joined),
        leader_ids=(100,),
        display_names={"100": "Nate"},
    )
    assert leader_no_bio_row == "• [Nate](https://discord.com/users/100) (Leader)"

    temp_row = format_party_member_row(
        member=temp_member,
        leader_ids=(100,),
        display_names={"200": "Bob"},
    )
    assert temp_row == "• [Bob](https://discord.com/users/200)"

    member_bio_row = format_party_member_row(
        member=PartyMember(
            user_id=200,
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=joined,
            expires_at=expires,
            bio="Tank",
        ),
        leader_ids=(100,),
        display_names={"200": "Bob"},
    )
    assert member_bio_row == "• [Bob](https://discord.com/users/200): Tank"

    summary = PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Bring potions",
        leader_ids=(100,),
        member_count=2,
    )
    assert (
        format_party_info_header(party=summary)
        == "## [zak] Zakum Run `Boss`\n-# 2 members *(Invite-only)*\n\nBring potions"
    )
    assert format_party_info_channel(channel_id=None) is None
    assert format_party_info_channel(channel_id=123456789) == "### Channel\n<#123456789>"
    assert (
        format_party_info_leaders(leader_ids=(100,), display_names={"100": "Alice"})
        == "### Leaders\n• [Alice](https://discord.com/users/100)"
    )
    assert format_party_info_leaders(leader_ids=()) == f"### Leaders\n{LEADERLESS_PARTY_NOTICE}"

    page = PartyMembersPage(
        members=(perm_leader, temp_member),
        page=0,
        page_size=15,
        total_count=2,
        total_pages=1,
    )

    # Role pill appears to the left of member count when present (or known_role_id matches) and hides when deleted.
    role_summary = replace(summary, role_id=555)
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
            known_role_id=555,
        )
        == "## [zak] Zakum Run `Boss`\n-# <@&555> • 1 member"
    )

    roster = format_party_members_roster(
        page=page,
        leader_ids=summary.leader_ids,
        display_names={"100": "Alice", "200": "Bob"},
    )
    assert roster.startswith("### Members\n")
    assert "[Alice](https://discord.com/users/100) (Leader): \\[Click\\](https://x.test)" in roster
    assert "• [Bob](https://discord.com/users/200)" in roster
    assert "**Leader**" not in roster
    assert "Permanent" not in roster
    assert "Temp" not in roster

    empty_summary = PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="Empty",
        alias="emp",
        category=PartyCategory.OTHER,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(),
        member_count=0,
    )
    empty_page = PartyMembersPage(
        members=(),
        page=0,
        page_size=15,
        total_count=0,
        total_pages=1,
    )
    assert format_party_info_header(party=empty_summary) == "## [emp] Empty `Other`\n-# 0 members"
    assert (
        format_party_info_header(party=replace(empty_summary, alias="__foo__", member_count=1))
        == "## [\\_\\_foo\\_\\_] Empty `Other`\n-# 1 member"
    )
    assert (
        format_party_members_roster(page=empty_page, leader_ids=()) == "### Members\n*No active members in this party.*"
    )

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
            party_id=uuid4(),
            server_id=1,
            name="Alpha Grinding",
            alias="alpha",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PUBLIC,
            member_count=1,
            leader_ids=(100,),
        ),
        PartyListEntry(
            party_id=uuid4(),
            server_id=1,
            name="Secret Boss",
            alias="sec",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            member_count=4,
            leader_ids=(200,),
        ),
    )
    assert format_party_list_row(entry=entries[0]) == "• [alpha] **Alpha Grinding**  `Training`"
    assert format_party_list_row(entry=entries[1]) == "• [sec] **Secret Boss**  *(Invite-only)* `Boss`"
    assert (
        format_party_list_row(
            entry=PartyListEntry(
                party_id=uuid4(),
                server_id=1,
                name="Underscore Party",
                alias="__foo__",
                category=PartyCategory.OTHER,
                access=PartyAccess.PUBLIC,
                member_count=1,
                leader_ids=(100,),
            )
        )
        == "• [\\_\\_foo\\_\\_] **Underscore Party**  `Other`"
    )
    list_body = format_party_list_body(
        list_page=PartyListPage(entries=entries, page=0, page_size=25, total_count=2, total_pages=1)
    )
    assert list_body == "• [alpha] **Alpha Grinding**  `Training`\n• [sec] **Secret Boss**  *(Invite-only)* `Boss`"

    assert format_party_title(alias="__zak__", name="Zakum *Run* [1]") == "## [\\_\\_zak\\_\\_] Zakum \\*Run\\* \\[1\\]"

    party_with_temp = _make_party(leader_ids=(200,), members=(temp_member,))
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
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 12, 30, tzinfo=UTC)
    party = _make_party()
    temp_member = PartyMember(
        user_id=200,
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=curr_time,
        expires_at=expires,
        bio="Tank",
    )

    join_msg = format_party_joined_message(
        result=JoinPartyResult(party=party, member=temp_member),
        actor_id=200,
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

    perm_member = PartyMember(user_id=100, joined_at=curr_time, bio="New bio")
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

    empty_private = _make_party(access=PartyAccess.PRIVATE, leader_ids=(), members=())
    leave_msg = format_party_left_message(
        result=LeavePartyResult(
            party=empty_private,
            is_leaderless=True,
            became_empty=True,
            is_private=True,
        ),
        actor_id=100,
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in leave_msg

    leave_empty_with_leader = format_party_left_message(
        result=LeavePartyResult(
            party=party,
            is_leaderless=False,
            became_empty=True,
            is_private=True,
        ),
        actor_id=100,
    )
    assert "The party is now empty." in leave_empty_with_leader
    assert PRIVATE_EMPTY_PARTY_NOTICE not in leave_empty_with_leader

    leave_non_empty_leaderless = format_party_left_message(
        result=LeavePartyResult(
            party=party,
            is_leaderless=True,
            became_empty=False,
            is_private=False,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE not in leave_non_empty_leaderless

    all_skipped = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(),
            skipped_user_ids=(100,),
        )
    )
    assert all_skipped == "<@100> is already in **Zakum Run** (`zak`)."

    partial_added = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(200, 300),
            skipped_user_ids=(100,),
        )
    )
    assert "<@200> and <@300>" in partial_added
    assert "as permanent member(s)" in partial_added
    assert "Skipped already-joined: <@100>." in partial_added

    temp_added = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(200, 300),
            skipped_user_ids=(100,),
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=expires,
            role_warnings=("role_assign_missing_permissions",),
        )
    )
    assert (
        f"Added <@200> and <@300> to **Zakum Run** (`zak`) as temporary member(s) "
        f"(expires <t:{int(expires.timestamp())}:R>)."
    ) in temp_added
    assert "(Skipped already-joined: <@100>.)" in temp_added
    assert "Manage Roles" in temp_added

    removed_msg = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=empty_private,
            removed_user_id=100,
            self_removed=False,
            is_leaderless=True,
            became_empty=True,
            is_private=True,
        )
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in removed_msg

    removed_empty_with_leader = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=party,
            removed_user_id=100,
            self_removed=False,
            is_leaderless=False,
            became_empty=True,
            is_private=True,
        )
    )
    assert "The party is now empty." in removed_empty_with_leader
    assert PRIVATE_EMPTY_PARTY_NOTICE not in removed_empty_with_leader

    removed_non_empty_leaderless = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=party,
            removed_user_id=100,
            self_removed=False,
            is_leaderless=True,
            became_empty=False,
            is_private=False,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE not in removed_non_empty_leaderless

    src_party = _make_party(name="Boss *Src* [1]", alias="src", access=PartyAccess.PRIVATE)
    dst_party = _make_party(name="Boss *Dst* [2]", alias="dst")
    moved_normal = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=True,
            added_to_destination=True,
            source_is_leaderless=False,
            source_became_empty=False,
            source_is_private=True,
            role_warnings=("role_assign_failed",),
        )
    )
    assert (
        "Moved <@200> from **Boss \\*Src\\* \\[1\\]** (`src`) to "
        "**Boss \\*Dst\\* \\[2\\]** (`dst`) as a permanent member." in moved_normal
    )
    assert "Could not assign the party role for `dst` due to a Discord API error." in moved_normal
    assert (
        "Could not assign the party role for `dst` because I am missing **Manage Roles** "
        "or the role is at/above my highest role."
    ) in format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=True,
            added_to_destination=True,
            source_is_leaderless=False,
            source_became_empty=False,
            source_is_private=True,
            role_warnings=(
                "role_unassign_missing_permissions",
                "role_unassign_failed",
                "role_assign_missing_permissions",
                "role_missing",
                "expired_role_unassign_failed",
            ),
        )
    )
    moved_all_warnings = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=True,
            added_to_destination=True,
            source_is_leaderless=False,
            source_became_empty=False,
            source_is_private=True,
            role_warnings=(
                "role_unassign_missing_permissions",
                "role_unassign_failed",
                "role_assign_missing_permissions",
                "role_assign_failed",
                "role_missing",
                "expired_role_unassign_failed",
            ),
        )
    )
    assert "\u26a0" not in moved_all_warnings
    assert "Could not remove the party role for `src` because I am missing **Manage Roles**" in moved_all_warnings
    assert "Could not remove the party role for `src` due to a Discord API error." in moved_all_warnings
    assert "Could not assign the party role for `dst` because I am missing **Manage Roles**" in moved_all_warnings
    assert "Could not assign the party role for `dst` due to a Discord API error." in moved_all_warnings
    assert "Party `dst`'s Discord role no longer exists in the server." in moved_all_warnings
    assert "Could not remove the party role from expired temporary member(s) due to a Discord API error." in (
        moved_all_warnings
    )

    moved_already_dest_empty = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=True,
            added_to_destination=False,
            source_is_leaderless=True,
            source_became_empty=True,
            source_is_private=True,
        )
    )
    assert (
        "<@200> is already in **Boss \\*Dst\\* \\[2\\]** (`dst`), "
        "so they were removed from **Boss \\*Src\\* \\[1\\]** (`src`)." in moved_already_dest_empty
    )
    assert "Party `src` is now empty." in moved_already_dest_empty
    assert (
        "Because `src` is private, empty, and has no leaders, "
        "only a server admin can join, add members, promote a leader, edit, or delete it." in moved_already_dest_empty
    )

    moved_empty_with_leader = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=100,
            removed_from_source=True,
            added_to_destination=True,
            source_is_leaderless=False,
            source_became_empty=True,
            source_is_private=True,
        )
    )
    assert "Party `src` is now empty." in moved_empty_with_leader
    assert "only a server admin" not in moved_empty_with_leader

    moved_absent_added = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=False,
            added_to_destination=True,
            source_is_leaderless=False,
            source_became_empty=False,
            source_is_private=False,
            role_warnings=("role_assign_missing_permissions",),
        )
    )
    assert "Added <@200> to **Boss \\*Dst\\* \\[2\\]** (`dst`) as permanent member(s)." in moved_absent_added
    assert "Manage Roles" in moved_absent_added

    moved_absent_already_dest = format_party_member_moved_message(
        outcome=MovePartyMemberOutcome(
            from_party=src_party,
            to_party=dst_party,
            target_user_id=200,
            removed_from_source=False,
            added_to_destination=False,
            source_is_leaderless=False,
            source_became_empty=False,
            source_is_private=False,
        )
    )
    assert moved_absent_already_dest == "<@200> is already in **Boss \\*Dst\\* \\[2\\]** (`dst`)."

    assert "already party leader(s)" in format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(party=party, promoted_user_ids=(), skipped_leader_ids=(100,))
    )
    promoted_msg = format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(
            party=party,
            promoted_user_ids=(200, 300),
            skipped_leader_ids=(100,),
        )
    )
    assert "Promoted <@200> and <@300> to leader" in promoted_msg
    assert "(Already leader(s): <@100>.)" in promoted_msg

    assert "not currently party leader(s)" in format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=(),
            skipped_non_leader_ids=(200,),
            became_leaderless=False,
        )
    )
    demoted_msg = format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=(100,),
            skipped_non_leader_ids=(200,),
            became_leaderless=True,
        )
    )
    assert "Demoted <@100> from leader" in demoted_msg
    assert "(Not leader(s): <@200>.)" in demoted_msg
    assert PARTY_BECAME_LEADERLESS_NOTICE in demoted_msg

    demoted_empty_private_msg = format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=_make_party(access=PartyAccess.PRIVATE, leader_ids=(), members=()),
            demoted_user_ids=(100,),
            skipped_non_leader_ids=(),
            became_leaderless=True,
        )
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in demoted_empty_private_msg
    assert PARTY_BECAME_LEADERLESS_NOTICE not in demoted_empty_private_msg

    demoted_non_empty_private_msg = format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=_make_party(access=PartyAccess.PRIVATE, leader_ids=()),
            demoted_user_ids=(100,),
            skipped_non_leader_ids=(),
            became_leaderless=True,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE in demoted_non_empty_private_msg
    assert PRIVATE_EMPTY_PARTY_NOTICE not in demoted_non_empty_private_msg

    demoted_empty_public_msg = format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=_make_party(access=PartyAccess.PUBLIC, leader_ids=(), members=()),
            demoted_user_ids=(100,),
            skipped_non_leader_ids=(),
            became_leaderless=True,
        )
    )
    assert PARTY_BECAME_LEADERLESS_NOTICE in demoted_empty_public_msg
    assert PRIVATE_EMPTY_PARTY_NOTICE not in demoted_empty_public_msg

    assert format_party_deleted_message(party=party) == "Party **Zakum Run** (`zak`) was deleted."

    assert format_party_role_warnings(warnings=()) is None
    formatted_warnings = format_party_role_warnings(
        warnings=("role_missing", "divider_role_missing", "role_missing"),
    )
    assert formatted_warnings == (
        "This party's Discord role no longer exists in the server.\n"
        "Created the party role at the default position because the configured party divider role no longer exists."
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
    assert "\u26a0" not in all_formatted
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
            is_leaderless=False,
            became_empty=False,
            is_private=False,
            role_warnings=("role_unassign_failed",),
        )
    )
    assert "Could not assign the party role" in format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(200,),
            skipped_user_ids=(),
            role_warnings=("role_assign_failed",),
        )
    )
    assert "expired temporary member(s)" in format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(),
            skipped_user_ids=(100,),
            role_warnings=("expired_role_unassign_missing_permissions",),
        )
    )
    assert "Could not remove the party role" in format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=party,
            removed_user_id=200,
            self_removed=False,
            is_leaderless=False,
            became_empty=False,
            is_private=False,
            role_warnings=("role_unassign_missing_permissions",),
        )
    )
    assert "expired temporary member(s)" in format_party_leaders_promoted_message(
        outcome=PromotePartyLeadersOutcome(
            party=party,
            promoted_user_ids=(),
            skipped_leader_ids=(100,),
            role_warnings=("expired_role_unassign_failed",),
        )
    )
    assert "expired temporary member(s)" in format_party_leaders_demoted_message(
        outcome=DemotePartyLeadersOutcome(
            party=party,
            demoted_user_ids=(100,),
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


_PARTY_ERROR_FORMAT_CASES: list[tuple[Any, str]] = [
    (PartyError.guild_only(), GUILD_ONLY_ERROR),
    (PartyError.name_missing(), "cannot be empty"),
    (PartyError.name_too_long(), "50 characters or fewer"),
    (PartyError.alias_missing(), "provide a party alias"),
    (PartyError.alias_invalid_format(alias="bad!"), "Invalid party alias `bad!`"),
    (PartyError.alias_reserved(alias="create"), "`create` is a reserved"),
    (PartyError.description_too_long(), "50 characters or fewer"),
    (PartyError.bio_too_long(), "50 characters or fewer"),
    (PartyError.duration(code=DurationErrorCode.MISSING), "specify a temporary duration"),
    (PartyError.duration(code=DurationErrorCode.MISSING_UNIT, raw_value="30"), "include a time unit with `30`"),
    (
        PartyError.duration(code=DurationErrorCode.UNPARSEABLE, raw_value="abc"),
        "Could not understand duration `abc`",
    ),
    (PartyError.duration(code=DurationErrorCode.NON_POSITIVE), "greater than zero"),
    (PartyError.duration(code=DurationErrorCode.TOO_SHORT), "at least 1 minute"),
    (PartyError.duration(code=DurationErrorCode.TOO_LONG), "cannot exceed 5 years"),
    (PartyError.parse(code=PartyErrorCode.PARSE_MISSING_ALIAS, action="join"), "Usage: `party join <alias>`"),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="add"),
        "Usage: `party <alias> add [@user...]`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="remove", token="kick"),
        "party <alias> kick @user",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="promote"),
        "Usage: `party <alias> promote @user...`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="demote"),
        "Usage: `party <alias> demote @user...`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="availability", token="avail"),
        "Usage: `party <alias> avail [when]`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="availability", token="availability"),
        "Usage: `party <alias> availability [when]`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE, action="edit"),
        "Usage: `party <alias> edit`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action="edit", alias="zak"),
        "Usage: `party zak edit`",
    ),
    (PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action="join"), "Usage: `party join <alias>`"),
    (PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action="list"), "Usage: `party list`"),
    (
        PartyError.parse(
            code=PartyErrorCode.PARSE_UNKNOWN_ACTION,
            action="unknown",
            alias="zak",
            token="dance",
        ),
        "Unknown party action `dance`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_MISSING_TARGETS, action="add", alias="zak"),
        "party zak add @user...",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_MISSING_TARGETS, action="promote", alias="zak"),
        "party zak promote @user...",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_MULTIPLE_TARGETS, action="remove", alias="zak"),
        "mention only one user",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_TOO_MANY_TARGETS, action="add", max_targets=1000),
        "up to 1000 users",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_TOO_MANY_TARGETS, action="promote", max_targets=25),
        "only promote up to 25 users",
    ),
    (PartyError.parse(code=PartyErrorCode.PARSE_ROLE_TARGET, action="add"), "cannot add a role"),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_MASS_MENTION_TARGET, action="remove"),
        "`@everyone` or `@here`",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_INVALID_TARGET_USAGE, action="add", alias="zak"),
        "Only `@user` mentions",
    ),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_INVALID_TARGET_USAGE, action="remove", alias="zak"),
        "Only a single `@user` mention",
    ),
    (PartyError.member_not_found(user_id="999"), "<@999>"),
    (PartyError.bot_target(action="add", is_system=False), "a bot"),
    (PartyError.bot_target(action="add", is_system=True), "a system account"),
    (PartyError.bot_target(action="move", is_system=False), "move a bot between parties"),
    (PartyError.bot_target(action="move", is_system=True), "move a system account between parties"),
    (PartyError.not_found(alias="zak"), "Could not find a party with alias `zak`"),
    (PartyError.not_found(party_id="abc"), PARTY_NO_LONGER_EXISTS_ERROR),
    (PartyError.already_exists(alias="zak"), "already exists"),
    (PartyError.permission_denied(action="edit", alias="zak", is_leaderless=True), "currently has no leaders"),
    (
        PartyError.permission_denied(action="edit", alias="zak"),
        "Only a party leader or a server admin can edit `zak`",
    ),
    (PartyError.private_join(alias="zak"), "is private"),
    (PartyError.already_member(alias="zak", user_id="100"), "already a member of `zak`"),
    (PartyError.not_member(alias="zak", user_id="100", action="leave"), "not a member of `zak`"),
    (PartyError.target_not_member(alias="zak", user_ids=("200",), action="remove"), "<@200> is not a member"),
    (PartyError.same_party(alias="zak"), "must be different (`zak`)"),
    (PartyError.same_party(), "must be different."),
    (PartyError.permission_denied(action="move", alias="dst"), "move members into `dst`"),
    (
        PartyError.permission_denied(action="move", alias="dst", is_leaderless=True),
        "only a server admin can move members into it",
    ),
    (PartyError.parse(code=PartyErrorCode.PARSE_MISSING_ALIAS, action="move"), "Usage: `party move @user"),
    (PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action="move"), "Usage: `party move @user"),
    (PartyError.parse(code=PartyErrorCode.PARSE_MISSING_TARGETS, action="move"), "mention a user to move"),
    (PartyError.parse(code=PartyErrorCode.PARSE_MULTIPLE_TARGETS, action="move"), "only one user"),
    (
        PartyError.parse(code=PartyErrorCode.PARSE_INVALID_TARGET_USAGE, action="move"),
        "Usage: `party move @user <from_alias> <to_alias>`",
    ),
    (PartyError.capacity_reached(alias="dst"), "Party `dst` cannot exceed 1000 members"),
    (PartyError.capacity_reached(), "cannot exceed 1000 members"),
    (PartyError.leader_capacity_reached(), "cannot exceed 25 leaders"),
    (
        PartyError.channel_invalid_type(channel_id=555),
        "Only text channels, public threads, and private threads can be attached to a party.",
    ),
    (
        PartyError.channel_invalid_type(),
        "Only text channels, public threads, and private threads can be attached to a party.",
    ),
    (
        PartyError.channel_already_attached(channel_id=555, conflict_alias="boss1"),
        "<#555> is already attached to party `boss1`. Detach it there first or choose a different channel.",
    ),
    (
        PartyError.channel_already_attached(channel_id=555),
        "<#555> is already attached to another party in this server.",
    ),
    (
        PartyError.channel_already_attached(channel_id=555, conflict_alias=""),
        "<#555> is already attached to another party in this server.",
    ),
    (
        PartyError(code=PartyErrorCode.CHANNEL_ALREADY_ATTACHED, context=PartyErrorContext()),
        "That channel is already attached to another party in this server.",
    ),
    (
        PartyError.permission_denied(action="channel", alias="zak"),
        "Only a party leader or a server admin can manage the channel for `zak`.",
    ),
    (
        PartyError.permission_denied(action="channel", alias="zak", is_leaderless=True),
        "only a server admin can manage the channel for it.",
    ),
    (
        PartyError.permission_denied(action="channel"),
        "Only a party leader or a server admin can manage the channel for this party.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="view", channel_id=555),
        "`grind` is a rotation, not a standard party. Use `/rotation view grind` instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="availability", channel_id=555),
        "Use `/rotation availability` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="join", channel_id=555),
        "Use `/rotation join` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="leave"),
        "Use `/rotation leave` in its bound channel instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="add", channel_id=555),
        "Use `/rotation member add` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="remove", channel_id=555),
        "Use `/rotation member remove` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="edit", channel_id=555),
        "Use `/rotation edit` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="promote", channel_id=555),
        "Use `/rotation promote` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="demote", channel_id=555),
        "Use `/rotation demote` in <#555> instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="channel", channel_id=555),
        "Use `/rotation channel` with `grind` instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="delete", channel_id=555),
        "Use `/rotation delete grind` instead.",
    ),
    (
        PartyError.rotation_party(alias="grind", action="self", channel_id=555),
        "Manage it with `/rotation` commands (for example `/rotation view grind`).",
    ),
    (
        PartyError.rotation_party(alias="grind"),
        "Manage it with `/rotation` commands (for example `/rotation view grind`).",
    ),
]


@pytest.mark.parametrize(("error", "expected_substring"), _PARTY_ERROR_FORMAT_CASES)
def test_format_party_error_message_covers_all_domain_errors(
    error: Any,
    expected_substring: str,
) -> None:
    rendered = format_party_error_message(error=error)
    assert expected_substring in rendered
    assert "\u26a0" not in rendered
    assert "\u2014" not in rendered


def test_format_party_error_message_covers_every_enum_code() -> None:
    covered = {error.code for error, _ in _PARTY_ERROR_FORMAT_CASES}
    assert covered == set(PartyErrorCode) | set(DurationErrorCode) | {CommonErrorCode.GUILD_ONLY}


def test_format_party_error_message_rejects_unsupported_errors() -> None:
    with pytest.raises(TypeError, match="Unsupported party error"):
        format_party_error_message(error=ServiceError(code=CommonErrorCode.GUILD_ONLY, context=EMPTY_ERROR_CONTEXT))  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Unsupported party error"):
        format_party_error_message(error=AdminPermissionError())  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Unsupported party error"):
        format_party_error_message(error=PartyError(code=CommonErrorCode.GUILD_ONLY, context=PartyErrorContext()))

    with pytest.raises(TypeError, match="Unsupported party error"):
        format_party_error_message(error=PartyError(code=DurationErrorCode.MISSING, context=EMPTY_ERROR_CONTEXT))


def test_party_error_factories_enforce_invariants_and_deduplicate() -> None:
    with pytest.raises(ValueError, match="Either alias or party_id must be provided"):
        PartyError.not_found()

    with pytest.raises(ValueError, match="user_ids must contain at least one user ID"):
        PartyError.target_not_member(alias="zak", action="remove", user_ids=[])

    with pytest.raises(ValueError, match="Unsupported party parse error code"):
        PartyError.parse(code=PartyErrorCode.NOT_MEMBER, action="join")

    dedup_target = PartyError.target_not_member(alias="zak", action="remove", user_ids=["2", "1", "2"])
    assert dedup_target.context.user_ids == ("2", "1")


def test_format_availability_remaining_duration_and_validation() -> None:
    assert format_availability_remaining_duration(remaining=timedelta(seconds=1)) == "<1 min"
    assert format_availability_remaining_duration(remaining=timedelta(seconds=59)) == "<1 min"
    assert format_availability_remaining_duration(remaining=timedelta(minutes=1)) == "1 min"
    assert format_availability_remaining_duration(remaining=timedelta(minutes=45)) == "45 mins"
    assert format_availability_remaining_duration(remaining=timedelta(minutes=59, seconds=40)) == "1 hr"
    assert format_availability_remaining_duration(remaining=timedelta(hours=1)) == "1 hr"
    assert format_availability_remaining_duration(remaining=timedelta(hours=2)) == "2 hrs"
    assert format_availability_remaining_duration(remaining=timedelta(hours=1, minutes=30)) == "1 hr 30 mins"
    assert format_availability_remaining_duration(remaining=timedelta(hours=2, minutes=1)) == "2 hrs 1 min"
    assert format_availability_remaining_duration(remaining=timedelta(days=1)) == "1 day"
    assert format_availability_remaining_duration(remaining=timedelta(days=1, hours=2)) == "1 day 2 hrs"
    assert format_availability_remaining_duration(remaining=timedelta(days=1, minutes=30)) == "1 day 30 mins"
    assert (
        format_availability_remaining_duration(remaining=timedelta(days=2, hours=1, minutes=15))
        == "2 days 1 hr 15 mins"
    )
    assert format_availability_remaining_duration(remaining=timedelta(days=7)) == "7 days"
    assert (
        format_availability_remaining_duration(
            remaining=timedelta(days=7),
            extends_beyond_lookahead=True,
            lookahead_days=7,
        )
        == "7+ days"
    )
    assert (
        format_availability_remaining_duration(
            remaining=timedelta(days=1),
            extends_beyond_lookahead=True,
            lookahead_days=1,
        )
        == "1+ day"
    )

    with pytest.raises(ValueError, match="positive timedelta"):
        format_availability_remaining_duration(remaining=timedelta(0))
    with pytest.raises(ValueError, match="positive"):
        format_availability_remaining_duration(remaining=timedelta(hours=1), lookahead_days=0)


def test_format_party_availability_header_entry_and_body() -> None:
    target_utc = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    epoch = int(target_utc.timestamp())
    summary = PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="Zakum *Squad* [A]",
        alias="zak_1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(100,),
        member_count=3,
    )

    now_result = PartyAvailabilityResult(summary=summary, target_utc=target_utc, is_now=True)
    now_header = format_party_availability_header(result=now_result)
    assert now_header == f"## [zak\\_1] Zakum \\*Squad\\* \\[A\\]\n-# Available now • <t:{epoch}:F>"

    future_result = PartyAvailabilityResult(summary=summary, target_utc=target_utc, is_now=False)
    future_header = format_party_availability_header(result=future_result)
    assert future_header == f"## [zak\\_1] Zakum \\*Squad\\* \\[A\\]\n-# Available at <t:{epoch}:F> (<t:{epoch}:R>)"

    full_entry = AvailablePartyMemberEntry(
        user_id=100,
        display_name="Nate [Boss]",
        available_until_utc=target_utc + timedelta(hours=2),
        remaining=timedelta(hours=2),
        character_name="grouchi",
        classicrank_character=ClassicRankCharacter(
            world="windia",
            name="grouchi",
            display_name="grouchi [1]",
            level=60,
            job="Bandit *Hero*",
            fame=10,
            profile_url="https://classicrank.com/chars/grouchi",
        ),
    )
    full_rendered = format_party_availability_entry(index=1, entry=full_entry)
    assert full_rendered == (
        "**1.** [Nate \\[Boss\\]](https://discord.com/users/100) (Bandit \\*Hero\\* Lv. 60)\n-# for 2 hrs"
    )
    assert "classicrank.com" not in full_rendered

    no_job_entry = AvailablePartyMemberEntry(
        user_id=101,
        display_name="Bob",
        available_until_utc=target_utc + timedelta(days=7),
        remaining=timedelta(days=7),
        extends_beyond_lookahead=True,
        character_name="Bobby",
        classicrank_character=ClassicRankCharacter(
            world="windia",
            name="Bobby",
            display_name="Bobby",
            level=45,
            job=None,
            fame=0,
            profile_url="javascript:alert(1)",
        ),
    )
    assert format_party_availability_entry(index=2, entry=no_job_entry, lookahead_days=7) == (
        "**2.** [Bob](https://discord.com/users/101) (Lv. 45)\n-# for 7+ days"
    )

    unverified_char_entry = AvailablePartyMemberEntry(
        user_id=102,
        display_name="Carol",
        available_until_utc=target_utc + timedelta(minutes=30),
        remaining=timedelta(minutes=30),
        character_name="Carol [Wiz]",
        classicrank_character=None,
    )
    assert format_party_availability_entry(index=3, entry=unverified_char_entry) == (
        "**3.** [Carol](https://discord.com/users/102)\n-# for 30 mins"
    )

    long_job_entry = AvailablePartyMemberEntry(
        user_id=103,
        display_name="Dan",
        available_until_utc=target_utc + timedelta(hours=1),
        remaining=timedelta(hours=1),
        character_name="DanChar",
        classicrank_character=ClassicRankCharacter(
            world="windia",
            name="DanChar",
            display_name="DanChar",
            level=99,
            job="*" * 100,
            fame=0,
        ),
    )
    assert format_party_availability_entry(index=4, entry=long_job_entry) == (
        f"**4.** [Dan](https://discord.com/users/103) ({'\\*' * 63}… Lv. 99)\n-# for 1 hr"
    )

    no_char_entry = AvailablePartyMemberEntry(
        user_id=104,
        display_name="Eve",
        available_until_utc=target_utc + timedelta(hours=1),
        remaining=timedelta(hours=1),
    )
    assert format_party_availability_entry(index=5, entry=no_char_entry) == (
        "**5.** [Eve](https://discord.com/users/104)\n-# for 1 hr"
    )

    with pytest.raises(ValueError, match="positive"):
        format_party_availability_entry(index=0, entry=no_char_entry)

    # Empty body variants
    empty_party_res = PartyAvailabilityResult(
        summary=replace(summary, member_count=0),
        target_utc=target_utc,
        is_now=True,
    )
    assert format_party_availability_body(result=empty_party_res) == "No active members in this party."
    assert format_party_availability_body(result=now_result) == "No members of this party are available right now."
    assert (
        format_party_availability_body(result=future_result) == "No members of this party are available at that time."
    )

    # Multi-page slicing and clamping
    entries = tuple(
        AvailablePartyMemberEntry(
            user_id=1000 + i,
            display_name=f"Member{i}",
            available_until_utc=target_utc + timedelta(hours=1),
            remaining=timedelta(hours=1),
        )
        for i in range(1, 13)
    )
    paginated_res = PartyAvailabilityResult(
        summary=replace(summary, member_count=12),
        target_utc=target_utc,
        is_now=True,
        entries=entries,
    )
    page0 = format_party_availability_body(result=paginated_res, page=0, page_size=10)
    assert "**1.** [Member1]" in page0
    assert "**10.** [Member10]" in page0
    assert "**11.**" not in page0

    page1 = format_party_availability_body(result=paginated_res, page=1, page_size=10)
    assert "**11.** [Member11]" in page1
    assert "**12.** [Member12]" in page1
    assert "**10.**" not in page1

    clamped = format_party_availability_body(result=paginated_res, page=99, page_size=10)
    assert clamped == page1

    with pytest.raises(ValueError, match="positive"):
        format_party_availability_body(result=paginated_res, page_size=0)


def test_party_channel_display_and_updated_note_formatting() -> None:
    assert format_party_channel_display(channel_id=None) == "Not set"
    assert format_party_channel_display(channel_id=123456789) == "<#123456789>"

    attached_party = _make_party(channel_id=555)
    cleared_party = _make_party(channel_id=None)
    assert (
        format_party_channel_updated_note(
            result=UpdatePartyChannelResult(party=attached_party, previous_channel_id=None, changed=True),
        )
        == "Attached <#555> to this party."
    )
    assert (
        format_party_channel_updated_note(
            result=UpdatePartyChannelResult(party=cleared_party, previous_channel_id=555, changed=True),
        )
        == "Cleared the attached channel."
    )
    assert (
        format_party_channel_updated_note(
            result=UpdatePartyChannelResult(party=attached_party, previous_channel_id=555, changed=False),
        )
        == "No changes were made."
    )


def test_format_party_validation_errors() -> None:
    single = format_party_validation_errors(errors=(PartyError.name_missing(),))
    assert single == format_party_error_message(error=PartyError.name_missing())

    multi = format_party_validation_errors(
        errors=(
            PartyError.name_missing(),
            PartyError.alias_reserved(alias="create"),
        )
    )
    assert multi.startswith("Please fix the following issues:\n")
    assert f"• {format_party_error_message(error=PartyError.name_missing())}" in multi
    assert f"• {format_party_error_message(error=PartyError.alias_reserved(alias='create'))}" in multi

    with pytest.raises(ValueError, match="at least one PartyError"):
        format_party_validation_errors(errors=())
