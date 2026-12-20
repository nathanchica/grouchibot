import dataclasses
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.classicrank.types import ClassicRankCharacter
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.types import PartySummary
from data.user_characters.models import UserCharacter
from data.user_settings.models import UserSettings
from services.availability.errors import (
    AvailabilityError,
    AvailabilityErrorCode,
    AvailabilityErrorContext,
    AvailabilityFindTimeReason,
)
from services.availability.types import AvailableUserWindow
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.party import availability as party_availability
from services.party.errors import PartyError, PartyErrorCode
from services.party.members import add_members_to_party, demote_leaders_from_party, join_server_party
from services.party.mutations import create_server_party
from services.party.types import (
    PARTY_AVAILABILITY_PAGE_SIZE,
    AvailablePartyMemberEntry,
    CreatePartyInput,
    JoinPartyInput,
    PartyAvailabilityResult,
    PartyByAlias,
    PartyById,
)
from tests.factories import make_party, make_party_member
from tests.services.party.helpers import (
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    assert_party_error_context,
    make_member,
    make_party_ctx,
    make_role_obj,
    patch_party_data_store,
)


def test_party_availability_dtos_validation_and_immutability() -> None:
    t1 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    assert PARTY_AVAILABILITY_PAGE_SIZE == 10

    cr_char = ClassicRankCharacter(world="windia", name="grouchi", display_name="grouchi", level=60, fame=10)
    entry_with_cr = AvailablePartyMemberEntry(
        user_id=222,
        display_name="Nate",
        available_until_utc=t2,
        remaining=timedelta(hours=2),
        character_name="grouchi",
        classicrank_character=cr_char,
    )
    entry_no_cr = AvailablePartyMemberEntry(
        user_id=333,
        display_name="Bob",
        available_until_utc=t2,
        remaining=timedelta(hours=2),
    )
    assert entry_with_cr.available_until_utc.tzinfo == UTC
    assert entry_with_cr.character_level == 60
    assert entry_no_cr.character_level is None

    with pytest.raises(ValueError, match="positive timedelta"):
        AvailablePartyMemberEntry(user_id=222, display_name="Nate", available_until_utc=t2, remaining=timedelta(0))
    with pytest.raises(ValueError, match="positive timedelta"):
        AvailablePartyMemberEntry(
            user_id=222,
            display_name="Nate",
            available_until_utc=t2,
            remaining=timedelta(seconds=-1),
        )

    summary = PartySummary(
        party_id=make_party(server_id=GUILD_ID, name="Bossing", alias="boss", category=PartyCategory.BOSS).id,
        server_id=GUILD_ID,
        name="Bossing",
        alias="boss",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222,),
        member_count=1,
    )
    result = PartyAvailabilityResult(
        summary=summary,
        target_utc=t1,
        is_now=True,
        lookahead_days=7,
        entries=(entry_with_cr,),
        role_warnings=("role_missing",),
    )
    assert result.total_count == 1
    assert result.is_empty is False
    assert result.role_warnings == ("role_missing",)
    assert PartyAvailabilityResult(summary=summary, target_utc=t1, is_now=True).is_empty is True

    with pytest.raises(ValueError, match="lookahead_days"):
        PartyAvailabilityResult(summary=summary, target_utc=t1, is_now=True, lookahead_days=0)

    for dto, field_name, value in (
        (entry_with_cr, "display_name", "X"),
        (result, "is_now", False),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(dto, field_name, value)


async def test_load_party_availability_validation_prereqs_and_missing_party(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    ctx = make_party_ctx(curr_time=curr_time)

    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=USER_2_ID, timezone=None))
    resolve_avail_mock = AsyncMock(return_value=())
    resolve_names_mock = AsyncMock(return_value={})
    get_chars_mock = AsyncMock(return_value={})
    cr_lookup_mock = AsyncMock()
    get_party_spy = AsyncMock(side_effect=store.get_party)
    prune_spy = AsyncMock(side_effect=store.delete_expired_party_members)

    monkeypatch.setattr(party_availability, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(party_availability, "resolve_available_users_at_utc", resolve_avail_mock)
    monkeypatch.setattr(party_availability, "resolve_display_names", resolve_names_mock)
    monkeypatch.setattr(party_availability, "get_first_user_characters", get_chars_mock)
    monkeypatch.setattr(party_availability, "lookup_classicrank_characters", cr_lookup_mock)
    monkeypatch.setattr(party_availability, "get_party", get_party_spy)
    monkeypatch.setattr(party_availability, "delete_expired_party_members", prune_spy)

    # 1. Invalid alias rejects before settings or DB lookups
    with pytest.raises(PartyError) as bad_alias_exc:
        await party_availability.load_party_availability(
            ctx=ctx,
            requester=USER_2_ID,
            party=PartyByAlias("invalid alias!"),
        )
    assert bad_alias_exc.value.code is PartyErrorCode.ALIAS_INVALID_FORMAT
    get_settings_mock.assert_not_awaited()
    get_party_spy.assert_not_awaited()

    # 2. Missing caller timezone fails before loading party or pruning expired members, even when raw_when=None
    with pytest.raises(AvailabilityError) as tz_exc:
        await party_availability.load_party_availability(
            ctx=ctx,
            requester=USER_2_ID,
            party=PartyByAlias("boss"),
            raw_when=None,
        )
    assert tz_exc.value.code is AvailabilityErrorCode.TIMEZONE_REQUIRED
    assert tz_exc.value.context == AvailabilityErrorContext(user_id=str(USER_2_ID), action="find")
    get_party_spy.assert_not_awaited()
    prune_spy.assert_not_awaited()

    # 3. Invalid <when> rejects before loading party
    get_settings_mock.return_value = UserSettings(user_id=USER_2_ID, timezone="America/Los_Angeles")
    with pytest.raises(AvailabilityError) as bad_when_exc:
        await party_availability.load_party_availability(
            ctx=ctx,
            requester=USER_2_ID,
            party=PartyByAlias("boss"),
            raw_when="tomorrow",
        )
    assert bad_when_exc.value.code is AvailabilityErrorCode.INVALID_FIND_TIME
    assert bad_when_exc.value.context == AvailabilityErrorContext(
        find_reason=AvailabilityFindTimeReason.MISSING_TIME,
        token="tomorrow",
    )
    get_party_spy.assert_not_awaited()

    # 4. Missing party by alias and by ID raise PARTY_NOT_FOUND
    with pytest.raises(PartyError) as missing_alias_exc:
        await party_availability.load_party_availability(
            ctx=ctx,
            requester=USER_2_ID,
            party=PartyByAlias("missing"),
        )
    assert missing_alias_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND

    missing_party_id = make_party(server_id=GUILD_ID, name="Temp", alias="temp", category=PartyCategory.OTHER).id
    with pytest.raises(PartyError) as missing_id_exc:
        await party_availability.load_party_availability(
            ctx=ctx,
            requester=USER_2_ID,
            party=PartyById(missing_party_id),
        )
    assert missing_id_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND
    resolve_avail_mock.assert_not_awaited()


async def test_load_party_availability_membership_filtering_expiration_and_short_circuits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    leader = make_member(user_id=LEADER_ID)
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)

    # Create party with a permanent member (u4) and two temporary members:
    # - u2 expires at +30m (already expired when checked at +40m)
    # - u3 expires at +2h (exact boundary when queried at +2h -> excluded for future query at +2h)
    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Zakum Squad", alias="zak", category=PartyCategory.BOSS),
    )
    party_id = created.party.id
    # Make LEADER_ID a non-member leader so we verify leaders outside `Party.members` are NOT included.
    await add_members_to_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyById(party_id),
        targets=[u4],
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=2)),
        actor=u2,
        party=PartyById(party_id),
        data=JoinPartyInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="30m"),
    )
    await join_server_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=3)),
        actor=u3,
        party=PartyById(party_id),
        data=JoinPartyInput(membership_type=PartyMembershipType.TEMPORARY, raw_duration="2h"),
    )
    # Replace LEADER_ID's membership row manually so LEADER_ID remains a leader only.
    stored_party = store.parties[party_id]
    store.parties[party_id] = make_party(
        id=stored_party.id,
        server_id=stored_party.server_id,
        name=stored_party.name,
        alias=stored_party.alias,
        category=stored_party.category,
        access=stored_party.access,
        role_id=9876543210,
        created_by=stored_party.created_by,
        leader_ids=[LEADER_ID],
        members=[m for m in stored_party.members if m.user_id != LEADER_ID],
        created_at=stored_party.created_at,
        updated_at=stored_party.updated_at,
    )

    monkeypatch.setattr(
        party_availability,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=USER_4_ID, timezone="America/Los_Angeles")),
    )
    resolve_avail_mock = AsyncMock(return_value=())
    resolve_names_mock = AsyncMock(return_value={})
    get_chars_mock = AsyncMock(return_value={})
    cr_lookup_mock = AsyncMock()
    monkeypatch.setattr(party_availability, "resolve_available_users_at_utc", resolve_avail_mock)
    monkeypatch.setattr(party_availability, "resolve_display_names", resolve_names_mock)
    monkeypatch.setattr(party_availability, "get_first_user_characters", get_chars_mock)
    monkeypatch.setattr(party_availability, "lookup_classicrank_characters", cr_lookup_mock)

    # At query_time (+40m + 3s), u2 is expired & pruned -> missing Manage Roles warning is surfaced.
    # Also querying "in 80m" hits u3's exact expiration (expires_at <= target_utc), excluding u3.
    query_now = curr_time + timedelta(minutes=40, seconds=3)
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    guild.get_role.return_value = make_role_obj(role_id=9876543210, name="Party-zak", position=5)
    guild.me = MagicMock()
    guild.me.guild_permissions = MagicMock(manage_roles=False)

    future_res = await party_availability.load_party_availability(
        ctx=make_party_ctx(guild=guild, curr_time=query_now),
        requester=USER_4_ID,
        party=PartyByAlias("ZAK"),
        raw_when="in 80m",
    )
    assert future_res.is_empty is True
    assert future_res.is_now is False
    assert future_res.target_utc == curr_time + timedelta(hours=2, seconds=3)
    assert future_res.role_warnings == ("expired_role_unassign_missing_permissions",)
    assert future_res.summary.alias == "zak"
    assert resolve_avail_mock.await_args is not None
    assert resolve_avail_mock.await_args.kwargs["user_ids"] == [USER_4_ID]
    assert resolve_avail_mock.await_args.kwargs["lookahead_days"] == 7
    resolve_names_mock.assert_not_awaited()
    get_chars_mock.assert_not_awaited()
    cr_lookup_mock.assert_not_awaited()
    # u2 was pruned from store.
    assert all(m.user_id != USER_2_ID for m in store.parties[party_id].members)

    # Querying "now" at query_now keeps permanent u4 AND still-active temp u3 (expires_at > query_now)
    resolve_avail_mock.reset_mock()
    await party_availability.load_party_availability(
        ctx=make_party_ctx(guild=guild, curr_time=query_now),
        requester=USER_4_ID,
        party=PartyById(party_id),
    )
    assert resolve_avail_mock.await_args is not None
    assert resolve_avail_mock.await_args.kwargs["user_ids"] == [USER_4_ID, USER_3_ID]

    # Empty eligible member list short-circuits resolve_available_users_at_utc entirely:
    # Create an empty party where the creator leaves (or empty members directly).
    empty_created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=LEADER_ID,
        data=CreatePartyInput(name="Empty Party", alias="empty", category=PartyCategory.OTHER),
    )
    await demote_leaders_from_party(
        ctx=make_party_ctx(curr_time=curr_time + timedelta(seconds=1)),
        actor=leader,
        party=PartyById(empty_created.party.id),
        targets=[leader],
    )
    store.parties[empty_created.party.id] = make_party(
        id=empty_created.party.id,
        server_id=GUILD_ID,
        name="Empty Party",
        alias="empty",
        category=PartyCategory.OTHER,
        members=[],
        leader_ids=[],
    )
    # Also test a party with only temporary members whose expiration <= future target_utc.
    temp_only = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=USER_4_ID,
        data=CreatePartyInput(name="Temp Only", alias="temponly", category=PartyCategory.OTHER),
    )
    stored_temp = store.parties[temp_only.party.id]
    store.parties[temp_only.party.id] = make_party(
        id=stored_temp.id,
        server_id=GUILD_ID,
        name="Temp Only",
        alias="temponly",
        category=PartyCategory.OTHER,
        leader_ids=[USER_4_ID],
        members=[
            make_party_member(
                party_id=stored_temp.id,
                user_id=USER_4_ID,
                membership_type=PartyMembershipType.TEMPORARY,
                joined_at=curr_time,
                expires_at=curr_time + timedelta(hours=1),
            )
        ],
    )

    resolve_avail_mock.reset_mock()
    empty_res = await party_availability.load_party_availability(
        ctx=make_party_ctx(curr_time=curr_time),
        requester=USER_4_ID,
        party=PartyByAlias("empty"),
    )
    assert empty_res.is_empty is True
    temp_only_future_res = await party_availability.load_party_availability(
        ctx=make_party_ctx(curr_time=curr_time),
        requester=USER_4_ID,
        party=PartyByAlias("temponly"),
        raw_when="in 2h",
    )
    assert temp_only_future_res.is_empty is True
    resolve_avail_mock.assert_not_awaited()


async def test_load_party_availability_enrichment_sorting_and_classicrank_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = patch_party_data_store(monkeypatch)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)  # 10:00 AM PST
    member_ids = [10, 20, 30, 40, 50, 60, 70]
    created = await create_server_party(
        ctx=make_party_ctx(curr_time=curr_time),
        creator=10,
        data=CreatePartyInput(name="Main Raid", alias="raid", category=PartyCategory.BOSS),
    )
    stored = store.parties[created.party.id]
    store.parties[created.party.id] = make_party(
        id=stored.id,
        server_id=GUILD_ID,
        name="Main Raid",
        alias="raid",
        category=PartyCategory.BOSS,
        leader_ids=[10],
        members=[make_party_member(party_id=stored.id, user_id=uid, joined_at=curr_time) for uid in member_ids],
    )

    monkeypatch.setattr(
        party_availability,
        "get_user_settings",
        AsyncMock(return_value=UserSettings(user_id=10, timezone="America/Los_Angeles")),
    )
    monkeypatch.setattr(
        party_availability,
        "resolve_available_users_at_utc",
        AsyncMock(
            return_value=(
                AvailableUserWindow(
                    user_id=10, available_until_utc=curr_time + timedelta(hours=2), remaining=timedelta(hours=2)
                ),
                AvailableUserWindow(
                    user_id=20, available_until_utc=curr_time + timedelta(hours=5), remaining=timedelta(hours=5)
                ),
                AvailableUserWindow(
                    user_id=30,
                    available_until_utc=curr_time + timedelta(days=7),
                    remaining=timedelta(days=7),
                    extends_beyond_lookahead=True,
                ),
                AvailableUserWindow(
                    user_id=40, available_until_utc=curr_time + timedelta(hours=2), remaining=timedelta(hours=2)
                ),
                AvailableUserWindow(
                    user_id=50, available_until_utc=curr_time + timedelta(hours=1), remaining=timedelta(hours=1)
                ),
                AvailableUserWindow(
                    user_id=60, available_until_utc=curr_time + timedelta(hours=8), remaining=timedelta(hours=8)
                ),
                AvailableUserWindow(
                    user_id=70, available_until_utc=curr_time + timedelta(hours=9), remaining=timedelta(hours=9)
                ),
            )
        ),
    )

    resolve_names_mock = AsyncMock(
        return_value={
            "10": "Bob",
            "20": "Carol",
            "30": "Dan",
            "40": "Alice",
            "50": "Eve",
            "60": "Frank",
            # Omit "70" deliberately to exercise the `User <id>` fallback.
        }
    )
    get_chars_mock = AsyncMock(
        return_value={
            10: UserCharacter(id=1, user_id=10, name="CharBob", normalized_name="charbob", created_at=curr_time),
            20: UserCharacter(id=2, user_id=20, name="CharCarol", normalized_name="charcarol", created_at=curr_time),
            30: UserCharacter(id=3, user_id=30, name="CharDan", normalized_name="chardan", created_at=curr_time),
            40: UserCharacter(id=4, user_id=40, name="CharAlice", normalized_name="charalice", created_at=curr_time),
            50: UserCharacter(id=5, user_id=50, name="CharEve", normalized_name="chareve", created_at=curr_time),
            60: UserCharacter(id=6, user_id=60, name="CharFrank", normalized_name="charfrank", created_at=curr_time),
        }
    )

    def _cr_res(name: str, level: int) -> tuple[str, ClassicRankLookupResult]:
        return (
            name,
            ClassicRankLookupResult(
                character=ClassicRankCharacter(world="windia", name=name, display_name=name, level=level, fame=5),
                fetched_at=curr_time,
                source=ClassicRankLookupSource.CACHE,
            ),
        )

    cr_lookup_mock = AsyncMock(
        return_value=ClassicRankBatchLookupResult(
            results=(
                _cr_res("CharEve", 120),
                _cr_res("CharDan", 60),
                _cr_res("CharCarol", 60),
                _cr_res("CharAlice", 60),
                _cr_res("CharBob", 60),
            ),
            missing_names=("CharFrank",),
        )
    )
    monkeypatch.setattr(party_availability, "resolve_display_names", resolve_names_mock)
    monkeypatch.setattr(party_availability, "get_first_user_characters", get_chars_mock)
    monkeypatch.setattr(party_availability, "lookup_classicrank_characters", cr_lookup_mock)

    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD_ID
    bot = MagicMock()
    bot.get_guild.return_value = guild

    requester_member = make_member(user_id=10, guild_id=GUILD_ID)
    requester_member.display_name = "  BobMember  "

    result = await party_availability.load_party_availability(
        ctx=make_party_ctx(bot=bot, curr_time=curr_time),
        requester=requester_member,
        party=PartyByAlias("raid"),
        existing_display_names={"20": "CachedCarol"},
    )

    bot.get_guild.assert_called_once_with(GUILD_ID)
    assert resolve_names_mock.await_args is not None
    assert resolve_names_mock.await_args.kwargs["guild"] is guild
    assert resolve_names_mock.await_args.kwargs["bot"] is bot
    assert resolve_names_mock.await_args.kwargs["user_ids"] == member_ids
    assert resolve_names_mock.await_args.kwargs["existing"] == {"20": "CachedCarol", "10": "BobMember"}
    assert get_chars_mock.await_args is not None
    assert get_chars_mock.await_args.kwargs["user_ids"] == member_ids

    assert result.total_count == 7
    assert result.is_empty is False
    assert result.is_now is True
    # Order: Eve (120) > Dan (60, 7+ days) > Carol (60, 5h) > Alice (60, 2h) > Bob (60, 2h) > Frank (char, no CR) > 70
    assert [e.user_id for e in result.entries] == [50, 30, 20, 40, 10, 60, 70]
    assert result.entries[5].character_name == "CharFrank"
    assert result.entries[5].classicrank_character is None
    assert result.entries[6].character_name is None
    assert result.entries[6].display_name == "User 70"

    # Existing display_names takes precedence over requester member seeding
    await party_availability.load_party_availability(
        ctx=make_party_ctx(guild=guild, curr_time=curr_time),
        requester=requester_member,
        party=PartyByAlias("raid"),
        existing_display_names={"10": "ExistingBob"},
    )
    assert resolve_names_mock.await_args is not None
    assert resolve_names_mock.await_args.kwargs["existing"] == {"10": "ExistingBob"}

    # ClassicRank failures degrade gracefully while keeping registered character names
    for cr_err in (
        ClassicRankError.upstream_unavailable(reason="down"),
        ClassicRankError.auth_failed(status_code=401, reason="bad_key"),
        RuntimeError("unexpected cr failure"),
    ):
        cr_lookup_mock.side_effect = cr_err
        degraded = await party_availability.load_party_availability(
            ctx=make_party_ctx(guild=guild, curr_time=curr_time),
            requester=10,
            party=PartyByAlias("raid"),
        )
        assert degraded.total_count == 7
        assert all(e.classicrank_character is None for e in degraded.entries)
        # User 70 (no char) stays last; remaining sorted by extends_beyond + remaining desc
        assert [e.user_id for e in degraded.entries] == [30, 60, 20, 40, 10, 50, 70]
        assert degraded.entries[1].character_name == "CharFrank"


async def test_load_party_availability_party_kind_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from data.party.constants import PartyKind

    curr_time = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    store = patch_party_data_store(monkeypatch)

    std_party = make_party(
        server_id=GUILD_ID,
        name="Standard",
        alias="std",
        party_kind=PartyKind.STANDARD,
        members=(make_party_member(user_id=10),),
    )
    rot_party = make_party(
        server_id=GUILD_ID,
        name="Grind",
        alias="grind",
        party_kind=PartyKind.ROTATION,
        channel_id=777002,
        members=(make_party_member(user_id=10),),
    )
    store.parties[std_party.id] = std_party
    store.parties[rot_party.id] = rot_party

    get_settings_mock = AsyncMock(return_value=UserSettings(user_id=10, timezone="UTC"))
    monkeypatch.setattr(party_availability, "get_user_settings", get_settings_mock)
    monkeypatch.setattr(
        party_availability,
        "resolve_available_users_at_utc",
        AsyncMock(return_value=[]),
    )

    # Default expected_party_kind=STANDARD rejects rotation parties with ROTATION_PARTY
    with pytest.raises(PartyError) as rot_exc:
        await party_availability.load_party_availability(
            ctx=make_party_ctx(curr_time=curr_time),
            requester=10,
            party=PartyByAlias("grind"),
        )
    assert rot_exc.value.code is PartyErrorCode.ROTATION_PARTY
    rot_ctx = assert_party_error_context(rot_exc.value)
    assert rot_ctx.action == "availability"
    assert rot_ctx.channel_id == "777002"

    # expected_party_kind=ROTATION succeeds for rotation (no temp pruning) and rejects standard as not_found
    prune_mock = AsyncMock()
    monkeypatch.setattr(party_availability, "delete_expired_party_members", prune_mock)

    rot_res = await party_availability.load_party_availability(
        ctx=make_party_ctx(curr_time=curr_time),
        requester=10,
        party=PartyById(rot_party.id),
        expected_party_kind=PartyKind.ROTATION,
    )
    assert rot_res.summary.party_id == rot_party.id
    assert rot_res.summary.party_kind is PartyKind.ROTATION
    prune_mock.assert_not_awaited()

    with pytest.raises(PartyError) as std_exc:
        await party_availability.load_party_availability(
            ctx=make_party_ctx(curr_time=curr_time),
            requester=10,
            party=PartyByAlias("std"),
            expected_party_kind=PartyKind.ROTATION,
        )
    assert std_exc.value.code is PartyErrorCode.PARTY_NOT_FOUND

    # Raw strings and invalid party kinds are rejected before querying settings or parties.
    get_settings_mock.reset_mock()
    store.get_party_calls.clear()
    for bad_kind in ("rotation", "rotatoin"):
        with pytest.raises(ValueError, match="Unsupported expected_party_kind"):
            await party_availability.load_party_availability(
                ctx=make_party_ctx(curr_time=curr_time),
                requester=10,
                party=PartyByAlias("grind"),
                expected_party_kind=bad_kind,  # type: ignore[arg-type]
            )
    get_settings_mock.assert_not_awaited()
    assert store.get_party_calls == []
