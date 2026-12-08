from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from data.common.types import UNSET as PG_UNSET
from data.config.constants import EmbedColor as PgEmbedColor
from data.fame.constants import FameCardAction as PgFameCardAction
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from data.party.constants import (
    PartyAccess as PgPartyAccess,
)
from data.party.constants import (
    PartyCategory as PgPartyCategory,
)
from data.party.constants import (
    PartyMembershipType as PgPartyMembershipType,
)
from data.party.types import (
    DeleteExpiredPartyMembersResult as PgDeleteExpiredPartyMembersResult,
)
from data.party.types import (
    ExpiredPartyMembers as PgExpiredPartyMembers,
)
from data.party.types import (
    PartyListEntry as PgPartyListEntry,
)
from data.party.types import (
    PartyListPage as PgPartyListPage,
)
from data.party.types import (
    PartyMembersPage as PgPartyMembersPage,
)
from data.party.types import (
    PartyRoleSnapshot,
)
from data.party.types import (
    PartySummary as PgPartySummary,
)
from db.constants import (
    EmbedColor,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.parties.types import UNSET as DB_UNSET
from services.data_adapters import (
    to_delete_expired_members_result,
    to_expired_party_members_tuple,
    to_fame_board_page,
    to_fame_card,
    to_party,
    to_party_info_summary,
    to_party_list_page,
    to_party_member,
    to_party_members_page,
    to_party_role_sync_state,
    to_pg_unset,
    to_server_config,
    to_user_timeout,
)


def test_to_pg_unset() -> None:
    assert to_pg_unset(DB_UNSET) is PG_UNSET
    assert to_pg_unset(None) is None
    assert to_pg_unset("raid") == "raid"


def test_to_server_config() -> None:
    pg_config = SimpleNamespace(
        server_id=123456,
        embed_color=PgEmbedColor.GOLD,
        admin_role_ids=[10, 20],
        blocked_role_ids=[30],
        party_divider_role_id=40,
        fame_emoji_id="999",
        defame_emoji_id="👎",
    )

    dto = to_server_config(config=pg_config)
    assert dto.server_id == "123456"
    assert dto.embed_color is EmbedColor.GOLD
    assert dto.admin_role_ids == ["10", "20"]
    assert dto.blocked_role_ids == ["30"]
    assert dto.party_divider_role_id == "40"
    assert dto.fame_emoji_id == "999"
    assert dto.defame_emoji_id == "👎"


def test_to_user_timeout() -> None:
    created = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
    pg_timeout = SimpleNamespace(
        server_id=111,
        user_id=222,
        moderator_id=333,
        created_at=created,
        expires_at=expires,
    )

    dto = to_user_timeout(timeout=pg_timeout)
    assert dto.server_id == "111"
    assert dto.user_id == "222"
    assert dto.moderator_id == "333"
    assert dto.created_at == created
    assert dto.expires_at == expires


def test_to_fame_card_and_board_page() -> None:
    card_uuid = UUID("12345678-1234-5678-1234-567812345678")
    created = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    pg_card = SimpleNamespace(
        card_id=card_uuid,
        server_id=111,
        actor_id=222,
        target_ids=[333, 444],
        action=PgFameCardAction.RAISE,
        created_at=created,
        expires_at=expires,
    )

    card_dto = to_fame_card(card=pg_card)
    assert card_dto.card_id == card_uuid.hex
    assert card_dto.server_id == "111"
    assert card_dto.actor_id == "222"
    assert card_dto.target_ids == ["333", "444"]
    assert card_dto.action == "raise"

    pg_board = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=10, delta=3),),
        page=1,
        page_size=25,
        total_count=26,
        total_pages=2,
    )
    board_dto = to_fame_board_page(page=pg_board)
    assert board_dto.page == 1
    assert board_dto.total_pages == 2
    assert len(board_dto.entries) == 1
    assert board_dto.entries[0].user_id == "333"
    assert board_dto.entries[0].total_fame == 10
    assert board_dto.entries[0].delta_7d == 3


def test_party_adapters_round_trip() -> None:
    party_uuid = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    joined = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    expires = datetime(2026, 1, 1, 10, 30, tzinfo=UTC)
    updated = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)

    pg_perm = SimpleNamespace(
        user_id=101,
        membership_type=PgPartyMembershipType.PERMANENT,
        bio="Main",
        joined_at=joined,
        expires_at=None,
    )
    pg_temp = SimpleNamespace(
        user_id=202,
        membership_type=PgPartyMembershipType.TEMPORARY,
        bio=None,
        joined_at=joined,
        expires_at=expires,
    )
    pg_party = SimpleNamespace(
        id=party_uuid,
        server_id=111,
        name="Alpha Squad",
        alias="alpha",
        category=PgPartyCategory.QUEST,
        access=PgPartyAccess.PRIVATE,
        description="Night runs",
        role_id=777,
        leader_ids=[101],
        members=[pg_perm, pg_temp],
        created_by=101,
        created_at=joined,
        updated_at=updated,
    )

    perm_dto = to_party_member(member=pg_perm)
    assert perm_dto.user_id == "101"
    assert perm_dto.membership_type is PartyMembershipType.PERMANENT

    party_dto = to_party(party=pg_party)
    assert party_dto.id == party_uuid
    assert party_dto.server_id == "111"
    assert party_dto.category is PartyCategory.QUEST
    assert party_dto.access is PartyAccess.PRIVATE
    assert party_dto.role_id == "777"
    assert party_dto.leader_ids == ["101"]
    assert [m.user_id for m in party_dto.members] == ["101", "202"]

    list_page = to_party_list_page(
        page=PgPartyListPage(
            entries=(
                PgPartyListEntry(
                    party_id=party_uuid,
                    server_id=111,
                    name="Alpha Squad",
                    alias="alpha",
                    category=PgPartyCategory.QUEST,
                    access=PgPartyAccess.PUBLIC,
                    member_count=2,
                    leader_ids=(101,),
                ),
            ),
            page=0,
            page_size=25,
            total_count=1,
            total_pages=1,
        )
    )
    assert list_page.entries[0].party_id == party_uuid
    assert list_page.entries[0].leader_ids == ("101",)

    pg_summary = PgPartySummary(
        party_id=party_uuid,
        server_id=111,
        name="Alpha Squad",
        alias="alpha",
        category=PgPartyCategory.BOSS,
        access=PgPartyAccess.PUBLIC,
        description=None,
        leader_ids=(101,),
        member_count=2,
        role_id=777,
    )
    summary_dto = to_party_info_summary(summary=pg_summary)
    assert summary_dto.party_id == party_uuid
    assert summary_dto.role_id == "777"

    members_page_dto = to_party_members_page(
        summary=pg_summary,
        page=PgPartyMembersPage(members=(pg_perm,), page=0, page_size=15, total_count=1, total_pages=1),
    )
    assert members_page_dto.party_id == party_uuid
    assert members_page_dto.members[0].user_id == "101"

    role_sync_dto = to_party_role_sync_state(
        snapshot=PartyRoleSnapshot(alias="alpha", role_id=777, active_member_ids=frozenset({101, 202}))
    )
    assert role_sync_dto.role_id == "777"
    assert role_sync_dto.active_member_ids == frozenset({"101", "202"})

    expired_pg = PgExpiredPartyMembers(
        server_id=111,
        party_id=party_uuid,
        alias="alpha",
        role_id=777,
        user_ids=(202,),
    )
    assert to_expired_party_members_tuple(entries=(expired_pg,))[0].user_ids == ("202",)
    sweep_dto = to_delete_expired_members_result(
        result=PgDeleteExpiredPartyMembersResult(parties_updated=1, members_deleted=1, expired_by_party=(expired_pg,))
    )
    assert sweep_dto.parties_updated == 1
    assert sweep_dto.members_deleted == 1
    assert sweep_dto.expired_by_party[0].party_id == party_uuid
