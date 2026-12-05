from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.models import Party, PartyMember
from db.parties import PartyListEntry, PartyListPage, PartyMembersPage
from services.party.actions import (
    AddPartyMembersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    PartySelfInfoResult,
    ReassignPartyHostResult,
    RemovePartyMemberResult,
    UpdatePartySelfResult,
)
from services.party.errors import (
    AlreadyPartyMemberError,
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    InvalidPartyBioError,
    InvalidPartyDescriptionError,
    InvalidPartyDurationError,
    InvalidPartyNameError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyGuildOnlyError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyParseError,
    PartyPermissionError,
    PartyTargetNotMemberError,
    PrivatePartyJoinError,
)
from utils.constants import GUILD_ONLY_ERROR
from views.party.formatting import (
    MAX_ANNOUNCEMENT_USERS_PER_CHUNK,
    MAX_DISCORD_MESSAGE_LENGTH,
    MAX_PARTY_MEMBER_NAME_LENGTH,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PRIVATE_EMPTY_PARTY_NOTICE,
    build_party_announcement_chunks,
    build_party_notice_embed,
    format_party_access_label,
    format_party_category_label,
    format_party_created_message,
    format_party_deleted_message,
    format_party_display_update_failed_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_host_reassigned_message,
    format_party_info_header,
    format_party_info_roster,
    format_party_joined_message,
    format_party_left_message,
    format_party_list_body,
    format_party_list_row,
    format_party_member_name,
    format_party_member_removed_message,
    format_party_member_row,
    format_party_members_added_message,
    format_party_pagination_footer,
    format_party_self_body,
    format_party_self_updated_note,
)


def _make_party(**overrides: Any) -> Party:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    host_member = PartyMember(user_id="100", joined_at=now, bio="Bishop Lv 265")
    data: dict[str, Any] = {
        "_id": ObjectId(),
        "server_id": "1",
        "name": "Zakum Run",
        "alias": "zak",
        "category": PartyCategory.BOSS,
        "access": PartyAccess.PUBLIC,
        "description": "Bring all-cures",
        "host_id": "100",
        "members": [host_member],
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

    # Pathological all-markdown display names never exceed max_length even after escaping.
    escaped_stars = format_party_member_name(user_id="100", display_name="*" * 30)
    assert len(escaped_stars) <= MAX_PARTY_MEMBER_NAME_LENGTH
    assert "\\*" in escaped_stars


def test_member_row_header_roster_list_and_self_formatting() -> None:
    joined = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    perm_host = PartyMember(user_id="100", joined_at=joined, bio="[Click](https://x.test)")
    temp_member = PartyMember(
        user_id="200",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=joined,
        expires_at=expires,
    )

    host_row = format_party_member_row(
        member=perm_host,
        host_id="100",
        display_names={"100": "Alice"},
    )
    assert host_row == "• Alice **Host** (Permanent): \\[Click\\](https://x.test)"

    temp_row = format_party_member_row(
        member=temp_member,
        host_id="100",
        display_names={"200": "Bob"},
    )
    assert temp_row == f"• Bob (Temp <t:{int(expires.timestamp())}:R>)"

    page = PartyMembersPage(
        party_id=ObjectId(),
        server_id="1",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        description="Bring potions",
        host_id="100",
        members=(perm_host, temp_member),
        page=0,
        page_size=25,
        total_count=2,
        total_pages=1,
    )
    header = format_party_info_header(page=page)
    assert header == "## [zak] Zakum Run\n`Boss` *(Invite-only)*\n\nBring potions"

    roster = format_party_info_roster(page=page, display_names={"100": "Alice", "200": "Bob"})
    assert "Alice **Host**" in roster
    assert "Bob (Temp" in roster

    empty_page = PartyMembersPage(
        party_id=ObjectId(),
        server_id="1",
        name="Empty",
        alias="emp",
        category=PartyCategory.OTHER,
        access=PartyAccess.PUBLIC,
        description=None,
        host_id=None,
        members=(),
        page=0,
        page_size=25,
        total_count=0,
        total_pages=1,
    )
    assert format_party_info_header(page=empty_page) == "## [emp] Empty\n`Other`"
    assert format_party_info_header(page=replace(empty_page, alias="__foo__")) == "## [\\_\\_foo\\_\\_] Empty\n`Other`"
    assert format_party_info_roster(page=empty_page) == "*No active members in this party.*"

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

    entries = (
        PartyListEntry(
            party_id=ObjectId(),
            server_id="1",
            name="Alpha Grinding",
            alias="alpha",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PUBLIC,
            member_count=1,
            host_id="100",
        ),
        PartyListEntry(
            party_id=ObjectId(),
            server_id="1",
            name="Secret Boss",
            alias="sec",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            member_count=4,
            host_id="200",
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
                host_id="100",
            )
        )
        == "• [\\_\\_foo\\_\\_] **Underscore Party**  `Other`"
    )
    list_body = format_party_list_body(
        list_page=PartyListPage(entries=entries, page=0, page_size=25, total_count=2, total_pages=1)
    )
    assert list_body == "• [alpha] **Alpha Grinding**  `Training`\n• [sec] **Secret Boss**  *(Invite-only)* `Boss`"

    party_with_temp = _make_party(host_id="200", members=[temp_member])
    self_body = format_party_self_body(
        self_info=PartySelfInfoResult(party=party_with_temp, member=temp_member, is_host=True),
        note="Saved!",
    )
    assert "Saved!" in self_body
    assert "- **Role:** **Host**" in self_body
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
        result=JoinPartyResult(party=party, member=temp_member, became_host=True),
        actor_id="200",
    )
    assert "<@200> joined **Zakum Run** (`zak`) as a **temporary** member" in join_msg
    assert "became the **party host**" in join_msg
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

    empty_private = _make_party(access=PartyAccess.PRIVATE, host_id=None, members=[])
    leave_msg = format_party_left_message(
        result=LeavePartyResult(
            party=empty_private,
            previous_host_id="100",
            new_host_id=None,
            host_reassigned=False,
            became_empty=True,
            is_private=True,
        ),
        actor_id="100",
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in leave_msg

    leave_reassigned = format_party_left_message(
        result=LeavePartyResult(
            party=party,
            previous_host_id="99",
            new_host_id="100",
            host_reassigned=True,
            became_empty=False,
            is_private=False,
        )
    )
    assert "<@100> is now the party host." in leave_reassigned

    all_skipped = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=(),
            skipped_user_ids=("100",),
            previous_host_id="100",
            new_host_id="100",
            host_assigned=False,
        )
    )
    assert all_skipped == "<@100> is already in **Zakum Run** (`zak`)."

    partial_added = format_party_members_added_message(
        outcome=AddPartyMembersOutcome(
            party=party,
            added_user_ids=("200", "300"),
            skipped_user_ids=("100",),
            previous_host_id=None,
            new_host_id="200",
            host_assigned=True,
        )
    )
    assert "<@200> and <@300>" in partial_added
    assert "<@200> is now the party host." in partial_added
    assert "Skipped already-joined: <@100>." in partial_added

    removed_msg = format_party_member_removed_message(
        result=RemovePartyMemberResult(
            party=empty_private,
            removed_user_id="100",
            self_removed=False,
            previous_host_id="100",
            new_host_id=None,
            host_reassigned=False,
            became_empty=True,
            is_private=True,
        )
    )
    assert PRIVATE_EMPTY_PARTY_NOTICE in removed_msg

    assert "already the host" in format_party_host_reassigned_message(
        result=ReassignPartyHostResult(party=party, previous_host_id="100", new_host_id="100", changed=False)
    )
    assert "now the host" in format_party_host_reassigned_message(
        result=ReassignPartyHostResult(party=party, previous_host_id="100", new_host_id="200", changed=True)
    )
    assert format_party_deleted_message(party=party) == "Party **Zakum Run** (`zak`) was deleted."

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
        (InvalidPartyAnnouncementError(reason="missing"), "cannot be empty"),
        (InvalidPartyAnnouncementError(reason="too_long"), "1000 characters or fewer"),
        (PartyParseError(reason="missing_alias", action="join"), "Usage: `party join <alias>`"),
        (PartyParseError(reason="alias_first_usage", action="add"), "Usage: `party <alias> add @user...`"),
        (PartyParseError(reason="alias_first_usage", action="remove", token="kick"), "party <alias> kick @user"),
        (PartyParseError(reason="alias_first_usage", action="host"), "Usage: `party <alias> host @user`"),
        (PartyParseError(reason="alias_first_usage", action="announce"), "Usage: `party <alias> announce <message>`"),
        (PartyParseError(reason="alias_first_usage", action="edit"), "Usage: `party <alias> edit`"),
        (PartyParseError(reason="unexpected_args", action="edit", alias="zak"), "Usage: `party zak edit`"),
        (PartyParseError(reason="unexpected_args", action="join"), "Usage: `party join <alias>`"),
        (PartyParseError(reason="unexpected_args", action="list"), "Usage: `party list`"),
        (PartyParseError(reason="unknown_action", alias="zak", token="dance"), "Unknown party action `dance`"),
        (PartyParseError(reason="missing_targets", action="add", alias="zak"), "party zak add @user..."),
        (PartyParseError(reason="missing_targets", action="host", alias="zak"), "party zak host @user"),
        (PartyParseError(reason="multiple_targets", action="remove", alias="zak"), "mention only one user"),
        (PartyParseError(reason="too_many_targets", action="add", max_targets=1000), "up to 1000 users"),
        (PartyParseError(reason="role_target", action="add"), "cannot add a role"),
        (PartyParseError(reason="mass_mention_target", action="remove"), "`@everyone` or `@here`"),
        (PartyParseError(reason="invalid_target_usage", action="add", alias="zak"), "Only `@user` mentions"),
        (PartyParseError(reason="invalid_target_usage", action="host", alias="zak"), "Only a single `@user` mention"),
        (PartyParseError(reason="missing_announcement", alias="zak"), "party zak announce <message>"),
        (PartyMemberNotFoundError(user_id=999), "<@999>"),
        (PartyBotTargetError(action="add", is_system=False), "a bot"),
        (PartyBotTargetError(action="add", is_system=True), "a system account"),
        (PartyNotFoundError(alias="zak"), "Could not find a party with alias `zak`"),
        (PartyNotFoundError(party_id="abc"), PARTY_NO_LONGER_EXISTS_ERROR),
        (PartyAlreadyExistsError(alias="zak"), "already exists"),
        (PartyPermissionError(action="edit", alias="zak", is_private_empty=True), "private and currently empty"),
        (PartyPermissionError(action="edit", alias="zak"), "Only the party host or a server admin can edit `zak`"),
        (PrivatePartyJoinError(alias="zak"), "is private"),
        (AlreadyPartyMemberError(alias="zak", user_id="100"), "already a member of `zak`"),
        (NotPartyMemberError(alias="zak", user_id="100"), "not a member of `zak`"),
        (PartyTargetNotMemberError(alias="zak", user_id="200", action="host"), "must already be a member"),
        (PartyTargetNotMemberError(alias="zak", user_id="200", action="remove"), "<@200> is not a member"),
        (PartyCapacityReachedError(), "cannot exceed 1000 members"),
    ],
)
def test_format_party_error_message_covers_all_domain_errors(
    error: Any,
    expected_substring: str,
) -> None:
    assert expected_substring in format_party_error_message(error=error)


def test_build_party_announcement_chunks_handles_small_and_1000_member_parties() -> None:
    small_chunks = build_party_announcement_chunks(
        alias="zak",
        actor_id=100,
        message="Starting in 5 minutes!",
        member_user_ids=["100", "200", "100"],
    )
    assert len(small_chunks) == 1
    assert small_chunks[0].content == ("**[zak] Announcement by <@100>:**\nStarting in 5 minutes!\n-# <@100> <@200>")
    escaped_chunks = build_party_announcement_chunks(
        alias="__foo__",
        actor_id=100,
        message="Hi",
        member_user_ids=["100"],
    )
    assert escaped_chunks[0].content == "**[\\_\\_foo\\_\\_] Announcement by <@100>:**\nHi\n-# <@100>"
    assert small_chunks[0].user_ids == (100, 200)
    allowed = small_chunks[0].allowed_mentions
    assert allowed.everyone is False
    assert allowed.roles is False
    assert [u.id for u in allowed.users] == [100, 200]

    # Worst-case 1000-member party with a max-length 1000-char announcement and 19-digit snowflakes.
    member_ids = [str(100_000_000_000_000_000 + idx) for idx in range(1000)]
    long_message = "X" * 1000
    large_chunks = build_party_announcement_chunks(
        alias="zakumrun",
        actor_id=member_ids[-1],
        message=long_message,
        member_user_ids=member_ids,
    )
    assert len(large_chunks) > 1
    expected_prefix = f"**[zakumrun] Announcement by <@{member_ids[-1]}>:**\n{long_message}\n-# "
    assert large_chunks[0].content.startswith(expected_prefix)
    for chunk in large_chunks:
        assert len(chunk.content) <= MAX_DISCORD_MESSAGE_LENGTH
        assert 1 <= len(chunk.user_ids) <= MAX_ANNOUNCEMENT_USERS_PER_CHUNK
    for overflow_chunk in large_chunks[1:]:
        assert overflow_chunk.content.startswith("^ <@")

    flattened_ids = [str(uid) for chunk in large_chunks for uid in chunk.user_ids]
    assert flattened_ids == member_ids

    with pytest.raises(ValueError, match="max_length must be positive"):
        build_party_announcement_chunks(alias="zak", actor_id=1, message="hi", member_user_ids=[1], max_length=0)
    with pytest.raises(ValueError, match="max_users_per_chunk"):
        build_party_announcement_chunks(
            alias="zak", actor_id=1, message="hi", member_user_ids=[1], max_users_per_chunk=101
        )
