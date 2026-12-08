from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import discord
import pytest

from data.common.errors import (
    DuplicateRecordError as PgDuplicateRecordError,
)
from data.common.errors import (
    PartyCapacityError as PgPartyCapacityError,
)
from data.common.errors import (
    PartyLeaderCapacityError as PgPartyLeaderCapacityError,
)
from data.common.types import UNSET as PG_UNSET
from data.config.constants import EmbedColor as PgEmbedColor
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
    CreatePartyLeadersResult,
    CreatePartyMembersResult,
    DeletePartyLeadersResult,
    DeletePartyMemberResult,
    MovePartyMemberResult,
    PartyRoleSnapshot,
    PermanentMembership,
    UpdatePartyMemberResult,
    UpdatePartyResult,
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
    PartySummary as PgPartySummary,
)
from db.constants import PartyCategory
from services.context import GuildContext
from services.party.common import load_party
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import (
    add_members_to_party,
    demote_leaders_from_party,
    join_server_party,
    leave_server_party,
    promote_members_to_leaders,
    remove_member_from_party,
    sweep_expired_party_members,
    update_party_self_info,
)
from services.party.move import move_member_between_parties
from services.party.mutations import create_server_party, delete_server_party, edit_server_party
from services.party.queries import (
    load_party_autocomplete_candidates,
    load_party_info_card,
    load_party_members_page,
    load_server_parties_page,
)
from services.party.role_sync import MemberRoleSyncSpec, sync_party_role_for_users, sync_party_role_rename
from services.party.types import (
    CreatePartyInput,
    EditPartyInput,
    JoinPartyInput,
    PartyActionContext,
    PartyRef,
)
from utils.experimentation import FeatureFlag

PARTY_UUID = UUID("11111111-2222-3333-4444-555555555555")
SECOND_PARTY_UUID = UUID("22222222-3333-4444-5555-666666666666")
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


def _pg_member(
    *,
    user_id: int = 1001,
    membership_type: PgPartyMembershipType = PgPartyMembershipType.PERMANENT,
    bio: str | None = None,
    expires_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        user_id=user_id,
        membership_type=membership_type,
        bio=bio,
        joined_at=NOW,
        expires_at=expires_at,
    )


def _pg_party(
    *,
    party_id: UUID = PARTY_UUID,
    alias: str = "bossing",
    name: str = "Bossing Squad",
    access: PgPartyAccess = PgPartyAccess.PUBLIC,
    role_id: int | None = 888,
    leader_ids: list[int] | None = None,
    members: list[SimpleNamespace] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=party_id,
        server_id=999,
        name=name,
        alias=alias,
        category=PgPartyCategory.BOSS,
        access=access,
        description="Weekly runs",
        role_id=role_id,
        leader_ids=[1001] if leader_ids is None else leader_ids,
        members=[_pg_member(user_id=1001)] if members is None else members,
        created_by=1001,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_member(*, user_id: int = 1001) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.system = False
    member.guild = MagicMock(id=999)
    return member


def _ctx(*, guild: discord.Guild | None = None) -> GuildContext:
    return GuildContext(db=None, guild_id=999, guild=guild, now=NOW)


@pytest.fixture(autouse=True)
def _enable_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "true")


async def test_queries_use_postgres_with_none_db() -> None:
    pg_summary = PgPartySummary(
        party_id=PARTY_UUID,
        server_id=999,
        name="Bossing Squad",
        alias="bossing",
        category=PgPartyCategory.BOSS,
        access=PgPartyAccess.PUBLIC,
        description=None,
        leader_ids=(1001,),
        member_count=1,
        role_id=888,
    )
    pg_list = PgPartyListPage(
        entries=(
            PgPartyListEntry(
                party_id=PARTY_UUID,
                server_id=999,
                name="Bossing Squad",
                alias="bossing",
                category=PgPartyCategory.BOSS,
                access=PgPartyAccess.PUBLIC,
                member_count=1,
                leader_ids=(1001,),
            ),
        ),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    pg_members = PgPartyMembersPage(
        members=(_pg_member(user_id=1001),),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    empty_prune = PgDeleteExpiredPartyMembersResult(parties_updated=0, members_deleted=0)

    with (
        patch("services.party.queries.pg_get_parties", new=AsyncMock(return_value=pg_list)) as mock_parties,
        patch("services.party.queries.pg_get_party_summary", new=AsyncMock(return_value=pg_summary)),
        patch("services.party.queries.pg_get_party_members", new=AsyncMock(return_value=pg_members)),
        patch(
            "services.party.queries.pg_delete_expired_party_members",
            new=AsyncMock(return_value=empty_prune),
        ),
    ):
        list_data = await load_server_parties_page(
            ctx=_ctx(),
            categories=(PartyCategory.BOSS,),
            member_user_id=1001,
        )
        assert list_data.page.entries[0].party_id == PARTY_UUID
        assert mock_parties.await_args.kwargs["categories"] == ["boss"]

        info_data = await load_party_info_card(ctx=_ctx(), party=PartyRef.by_alias("bossing"))
        assert info_data.summary.party_id == PARTY_UUID
        assert info_data.summary.role_id == "888"

        members_data = await load_party_members_page(ctx=_ctx(), party=PartyRef.by_id(PARTY_UUID))
        assert members_data.page.party_id == PARTY_UUID
        assert members_data.page.members[0].user_id == "1001"

        candidates = await load_party_autocomplete_candidates(
            ctx=_ctx(),
            user=_make_member(),
            scope="member",
            prefix="bo",
        )
        assert len(candidates) == 1
        assert candidates[0].party_id == PARTY_UUID


async def test_load_party_prunes_expired_when_present() -> None:
    expired_member = _pg_member(
        user_id=1002,
        membership_type=PgPartyMembershipType.TEMPORARY,
        expires_at=NOW,
    )
    dirty_party = _pg_party(members=[_pg_member(user_id=1001), expired_member])
    clean_party = _pg_party(members=[_pg_member(user_id=1001)])
    prune_res = PgDeleteExpiredPartyMembersResult(
        parties_updated=1,
        members_deleted=1,
        expired_by_party=(
            PgExpiredPartyMembers(server_id=999, party_id=PARTY_UUID, alias="bossing", role_id=888, user_ids=(1002,)),
        ),
    )

    with (
        patch("services.party.common.pg_get_party", new=AsyncMock(side_effect=[dirty_party, clean_party])),
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=prune_res)),
    ):
        loaded = await load_party(
            ctx=PartyActionContext(db=None, guild_id=999, now=NOW),
            party=PartyRef.by_id(PARTY_UUID),
        )
    assert loaded.id == PARTY_UUID
    assert [m.user_id for m in loaded.members] == ["1001"]


async def test_mutations_create_edit_delete_use_postgres() -> None:
    guild = MagicMock(spec=discord.Guild, id=999)
    pg_created = _pg_party(role_id=None)
    pg_with_role = _pg_party(role_id=777)
    pg_edited = _pg_party(alias="bosses", name="Bosses", role_id=777)
    pg_config = SimpleNamespace(
        server_id=999,
        embed_color=PgEmbedColor.BLURPLE,
        admin_role_ids=[],
        blocked_role_ids=[],
        party_divider_role_id=555,
        fame_emoji_id=None,
        defame_emoji_id=None,
    )

    with (
        patch("services.party.mutations.pg_create_party", new=AsyncMock(return_value=pg_created)),
        patch("services.party.mutations.pg_get_server_config", new=AsyncMock(return_value=pg_config)),
        patch(
            "services.party.mutations.create_party_role",
            new=AsyncMock(return_value=SimpleNamespace(role_id="777", role=None, warnings=())),
        ),
        patch(
            "services.party.mutations.pg_update_party",
            new=AsyncMock(
                side_effect=[
                    UpdatePartyResult(party=pg_with_role),
                    UpdatePartyResult(party=pg_edited),
                ]
            ),
        ) as mock_pg_update,
        patch("services.party.mutations.sync_party_role_for_users", new=AsyncMock(return_value=())),
        patch("services.party.mutations.sync_party_role_rename", new=AsyncMock(return_value=())),
    ):
        created = await create_server_party(
            ctx=_ctx(guild=guild),
            creator=_make_member(),
            data=CreatePartyInput(name="Bossing Squad", alias="bossing", category=PartyCategory.BOSS),
        )
        assert created.party.id == PARTY_UUID
        assert created.party.role_id == "777"

        with (
            patch(
                "services.party.common.pg_delete_expired_party_members",
                new=AsyncMock(return_value=PgDeleteExpiredPartyMembersResult(0, 0)),
            ),
            patch("services.party.common.pg_get_party", new=AsyncMock(return_value=pg_with_role)),
        ):
            edited = await edit_server_party(
                ctx=_ctx(guild=guild),
                actor=_make_member(),
                party_id=PARTY_UUID,
                changes=EditPartyInput(alias="bosses"),
            )
        assert edited.party.alias == "bosses"
        edit_kwargs = mock_pg_update.await_args.kwargs
        assert edit_kwargs["name"] is PG_UNSET
        assert edit_kwargs["alias"] == "bosses"

    with patch("services.party.mutations.pg_create_party", new=AsyncMock(side_effect=PgDuplicateRecordError("dup"))):
        with pytest.raises(PartyError) as exc_info:
            await create_server_party(
                ctx=_ctx(),
                creator=_make_member(),
                data=CreatePartyInput(name="Bossing Squad", alias="bossing", category=PartyCategory.BOSS),
            )
        assert exc_info.value.code is PartyErrorCode.ALREADY_EXISTS

    with (
        patch(
            "services.party.common.pg_delete_expired_party_members",
            new=AsyncMock(return_value=PgDeleteExpiredPartyMembersResult(0, 0)),
        ),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=pg_edited)),
        patch("services.party.mutations.pg_delete_party", new=AsyncMock(return_value=pg_edited)),
    ):
        deleted = await delete_server_party(
            ctx=_ctx(),
            actor=_make_member(),
            party=PartyRef.by_id(PARTY_UUID),
        )
    assert deleted.party.id == PARTY_UUID


async def test_member_and_leader_mutations_use_postgres() -> None:
    empty_prune = PgDeleteExpiredPartyMembersResult(parties_updated=0, members_deleted=0)
    party_before = _pg_party(members=[_pg_member(user_id=1001)])
    party_joined = _pg_party(members=[_pg_member(user_id=1001), _pg_member(user_id=1002)])
    temp_member = _pg_member(user_id=1002, membership_type=PgPartyMembershipType.TEMPORARY, expires_at=NOW)
    party_with_temp = _pg_party(members=[_pg_member(user_id=1001), temp_member])
    party_upgraded = _pg_party(members=[_pg_member(user_id=1001), _pg_member(user_id=1002, bio="Ready")])
    party_demoted = _pg_party(leader_ids=[], members=[_pg_member(user_id=1001)])

    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_before)),
        patch(
            "services.party.members.pg_create_party_members",
            new=AsyncMock(
                return_value=CreatePartyMembersResult(party=party_joined, created_user_ids=(1002,), skipped_user_ids=())
            ),
        ),
    ):
        joined = await join_server_party(
            ctx=_ctx(),
            actor=_make_member(user_id=1002),
            party=PartyRef.by_id(PARTY_UUID),
            data=JoinPartyInput(),
        )
        assert joined.member.user_id == "1002"

    # Duplicate join reported via empty created_user_ids maps to ALREADY_MEMBER.
    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_before)),
        patch(
            "services.party.members.pg_create_party_members",
            new=AsyncMock(
                return_value=CreatePartyMembersResult(party=party_joined, created_user_ids=(), skipped_user_ids=(1002,))
            ),
        ),
    ):
        with pytest.raises(PartyError) as exc_info:
            await join_server_party(
                ctx=_ctx(),
                actor=_make_member(user_id=1002),
                party=PartyRef.by_id(PARTY_UUID),
            )
        assert exc_info.value.code is PartyErrorCode.ALREADY_MEMBER

    # Temp -> permanent upgrade is computed without `.upgraded` field on PG result.
    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_with_temp)),
        patch(
            "services.party.members.pg_update_party_member",
            new=AsyncMock(return_value=UpdatePartyMemberResult(party=party_upgraded, found=True)),
        ) as mock_update_member,
    ):
        self_updated = await update_party_self_info(
            ctx=_ctx(),
            actor=_make_member(user_id=1002),
            party_id=PARTY_UUID,
            bio="Ready",
            upgrade_to_permanent=True,
        )
        assert self_updated.upgraded is True
        assert self_updated.bio_changed is True
        assert self_updated.changed is True
        assert isinstance(mock_update_member.await_args.kwargs["membership"], PermanentMembership)

    # Leave + remove + add + promote + demote + capacity errors.
    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_joined)),
        patch(
            "services.party.members.pg_delete_party_member",
            new=AsyncMock(return_value=DeletePartyMemberResult(party=party_before, deleted=True)),
        ),
    ):
        left = await leave_server_party(ctx=_ctx(), actor=_make_member(user_id=1002), party=PartyRef.by_id(PARTY_UUID))
        assert left.became_empty is False
        removed = await remove_member_from_party(
            ctx=_ctx(),
            actor=_make_member(user_id=1001),
            party=PartyRef.by_id(PARTY_UUID),
            target=_make_member(user_id=1002),
        )
        assert removed.removed_user_id == "1002"

    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_before)),
        patch(
            "services.party.members.pg_create_party_members",
            new=AsyncMock(side_effect=PgPartyCapacityError(max_members=2, current_count=2, requested_count=1)),
        ),
    ):
        with pytest.raises(PartyError) as exc_info:
            await add_members_to_party(
                ctx=_ctx(),
                actor=_make_member(user_id=1001),
                party=PartyRef.by_id(PARTY_UUID),
                targets=(_make_member(user_id=1002),),
            )
        assert exc_info.value.code is PartyErrorCode.CAPACITY_REACHED

    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_before)),
        patch(
            "services.party.members.pg_create_party_leaders",
            new=AsyncMock(side_effect=PgPartyLeaderCapacityError(max_leaders=3, current_count=3, requested_count=1)),
        ),
    ):
        with pytest.raises(PartyError) as exc_info:
            await promote_members_to_leaders(
                ctx=_ctx(),
                actor=_make_member(user_id=1001),
                party=PartyRef.by_id(PARTY_UUID),
                targets=(_make_member(user_id=1002),),
            )
        assert exc_info.value.code is PartyErrorCode.LEADER_CAPACITY_REACHED

    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(return_value=party_before)),
        patch(
            "services.party.members.pg_create_party_leaders",
            new=AsyncMock(
                return_value=CreatePartyLeadersResult(
                    party=_pg_party(leader_ids=[1001, 1002]), created_user_ids=(1002,), skipped_user_ids=()
                )
            ),
        ),
        patch(
            "services.party.members.pg_delete_party_leaders",
            new=AsyncMock(
                return_value=DeletePartyLeadersResult(
                    party=party_demoted, deleted_user_ids=(1001,), skipped_user_ids=()
                )
            ),
        ),
    ):
        promoted = await promote_members_to_leaders(
            ctx=_ctx(),
            actor=_make_member(user_id=1001),
            party=PartyRef.by_id(PARTY_UUID),
            targets=(_make_member(user_id=1002),),
        )
        assert promoted.promoted_user_ids == ("1002",)
        demoted = await demote_leaders_from_party(
            ctx=_ctx(),
            actor=_make_member(user_id=1001),
            party=PartyRef.by_id(PARTY_UUID),
            targets=(_make_member(user_id=1001),),
        )
        assert demoted.became_leaderless is True

    sweep_pg = PgDeleteExpiredPartyMembersResult(
        parties_updated=1,
        members_deleted=1,
        expired_by_party=(
            PgExpiredPartyMembers(server_id=999, party_id=PARTY_UUID, alias="bossing", role_id=None, user_ids=(1002,)),
        ),
    )
    with patch("services.party.members.pg_delete_expired_party_members", new=AsyncMock(return_value=sweep_pg)):
        sweep_res = await sweep_expired_party_members(db=None, now=NOW)
    assert sweep_res.parties_updated == 1
    assert sweep_res.expired_by_party[0].party_id == PARTY_UUID


async def test_move_and_role_sync_use_postgres() -> None:
    empty_prune = PgDeleteExpiredPartyMembersResult(parties_updated=0, members_deleted=0)
    from_party = _pg_party(party_id=PARTY_UUID, alias="from_p", members=[_pg_member(user_id=1002)])
    to_party_pg = _pg_party(party_id=SECOND_PARTY_UUID, alias="to_p", members=[_pg_member(user_id=1001)])
    moved_from = _pg_party(party_id=PARTY_UUID, alias="from_p", members=[])
    moved_to = _pg_party(
        party_id=SECOND_PARTY_UUID, alias="to_p", members=[_pg_member(user_id=1001), _pg_member(user_id=1002)]
    )

    with (
        patch("services.party.common.pg_delete_expired_party_members", new=AsyncMock(return_value=empty_prune)),
        patch("services.party.common.pg_get_party", new=AsyncMock(side_effect=[from_party, to_party_pg])),
        patch(
            "services.party.move.pg_move_party_member",
            new=AsyncMock(
                return_value=MovePartyMemberResult(
                    from_party=moved_from,
                    to_party=moved_to,
                    removed_from_source=True,
                    added_to_destination=True,
                )
            ),
        ),
    ):
        outcome = await move_member_between_parties(
            ctx=_ctx(),
            actor=_make_member(user_id=1001),
            from_party=PartyRef.by_id(PARTY_UUID),
            to_party=PartyRef.by_id(SECOND_PARTY_UUID),
            target=_make_member(user_id=1002),
        )
    assert outcome.removed_from_source is True
    assert outcome.added_to_destination is True
    assert outcome.source_became_empty is True

    guild = MagicMock(spec=discord.Guild, id=999)
    party_ctx = PartyActionContext(db=None, guild_id=999, guild=guild, now=NOW)
    with (
        patch(
            "services.party.role_sync.pg_get_party_role_snapshot",
            new=AsyncMock(
                return_value=PartyRoleSnapshot(alias="bosses", role_id=888, active_member_ids=frozenset({1001}))
            ),
        ),
        patch("services.party.role_sync.rename_party_role", new=AsyncMock(return_value=())) as mock_rename,
        patch("services.party.role_sync.assign_party_role_to_members", new=AsyncMock(return_value=())) as mock_assign,
    ):
        assert await sync_party_role_rename(ctx=party_ctx, party_id=PARTY_UUID) == ()
        mock_rename.assert_awaited_once()
        assert (
            await sync_party_role_for_users(
                ctx=party_ctx,
                spec=MemberRoleSyncSpec(
                    party_id=PARTY_UUID,
                    fallback_role_id="888",
                    user_ids=("1001",),
                    expected_member=True,
                    reason="sync",
                ),
            )
            == ()
        )
        mock_assign.assert_awaited_once()
