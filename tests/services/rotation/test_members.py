from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from data.classicrank.models import ClassicRankCharacterRecord
from data.metrics.constants import MetricName
from data.party.constants import PartyAccess
from data.rotation.constants import RotationCheckinStatus
from data.rotation.types import VacatedRotationShift
from services.classicrank import warmup as classicrank_warmup
from services.classicrank.errors import ClassicRankError
from services.classicrank.warmup import wait_for_classicrank_warmups
from services.context import GuildContext
from services.rotation import members as rotation_members
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.members import (
    add_members_to_rotation,
    join_server_rotation,
    leave_server_rotation,
    load_rotation_members_page,
    remove_member_from_rotation,
)
from services.rotation.rotations import create_server_rotation
from services.rotation.types import RotationRef
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    CHANNEL_ID_1,
    GUILD_ID,
    USER_2_ID,
    USER_3_ID,
    USER_4_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    patch_rotation_data_layer,
    seed_eligible_user,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_join_leave_and_classicrank_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    metric_mock = MagicMock()
    monkeypatch.setattr(rotation_members, "increment_metric", metric_mock)
    warmup_mock = AsyncMock(side_effect=ClassicRankError.upstream_unavailable(status_code=503))
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", warmup_mock)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,), display_name="AdminUser")
    u2 = make_member(user_id=USER_2_ID, display_name="PlayerTwo")
    u3 = make_member(user_id=USER_3_ID, display_name="PlayerThree")
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, u2, u3], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    rot = (
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=ch1,
            name="Henesys",
            alias="hene",
            access=PartyAccess.PUBLIC,
        )
    ).rotation

    # User 3 lacks prerequisites -> rejected.
    with pytest.raises(RotationError) as prereq_err:
        await join_server_rotation(ctx=ctx, actor=u3, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert prereq_err.value.code == RotationErrorCode.PREREQUISITES_NOT_MET

    # User 2 meets all 3 prerequisites -> joins, gets role, triggers failure-suppressed warmup.
    seed_eligible_user(store=store, user_id=USER_2_ID, character_name="NightLord", curr_time=NOW)
    joined = await join_server_rotation(ctx=ctx, actor=u2, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert joined.active_character_name == "NightLord"
    assert joined.member.user_id == USER_2_ID
    u2.add_roles.assert_awaited_once()
    await wait_for_classicrank_warmups()
    warmup_mock.assert_awaited_once()
    assert warmup_mock.await_args.kwargs["names"] == ("NightLord",)
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_MEMBER_JOINED

    # Duplicate join rejected.
    with pytest.raises(RotationError) as dup_err:
        await join_server_rotation(ctx=ctx, actor=u2, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert dup_err.value.code == RotationErrorCode.ALREADY_MEMBER

    # Private rotation blocks non-leader/non-admin join.
    store.rotations[rot.id].party.access = PartyAccess.PRIVATE
    seed_eligible_user(store=store, user_id=USER_3_ID, character_name="Bishop", curr_time=NOW)
    with pytest.raises(RotationError) as priv_err:
        await join_server_rotation(ctx=ctx, actor=u3, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert priv_err.value.code == RotationErrorCode.PRIVATE_JOIN

    # Leaving calls shared remove_rotation_member and unassigns role.
    seed_slot_id = uuid4()
    vacated = VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=seed_slot_id,
        user_id=USER_2_ID,
        original_start_utc=NOW - timedelta(hours=1),
        original_end_utc=NOW + timedelta(hours=3),
        vacated_start_utc=NOW,
        vacated_end_utc=NOW + timedelta(hours=3),
        was_active=True,
        checkin_status=RotationCheckinStatus.CONFIRMED,
    )
    store.cleanup_results[(rot.id, USER_2_ID)] = (2, (seed_slot_id,), (vacated,))
    left = await leave_server_rotation(ctx=ctx, actor=u2, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert left.priorities_deleted == 2
    assert left.cleared_seed_slot_ids == (seed_slot_id,)
    assert left.vacated_shifts == (vacated,)
    u2.remove_roles.assert_awaited_once()
    assert len(store.remove_member_calls) == 1
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_MEMBER_LEFT


async def test_add_and_remove_rotation_members_batch_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    metric_mock = MagicMock()
    monkeypatch.setattr(rotation_members, "increment_metric", metric_mock)
    warmup_mock = AsyncMock()
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", warmup_mock)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    u2 = make_member(user_id=USER_2_ID)
    u3 = make_member(user_id=USER_3_ID)
    u4 = make_member(user_id=USER_4_ID)
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, u2, u3, u4], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    await create_server_rotation(
        ctx=ctx,
        creator=admin,
        channel=ch1,
        name="Henesys",
        alias="hene",
    )

    seed_eligible_user(store=store, user_id=USER_2_ID, character_name="CharTwo", curr_time=NOW)
    seed_eligible_user(store=store, user_id=USER_3_ID, character_name="CharThree", curr_time=NOW)
    # User 4 has no prerequisites.

    # Non-leader cannot add members.
    with pytest.raises(RotationError) as denied:
        await add_members_to_rotation(
            ctx=ctx,
            actor=u2,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            targets=[u2],
        )
    assert denied.value.code == RotationErrorCode.PERMISSION_DENIED

    # First add u2 alone, then batch-add u2 (already member), u3 (eligible), u4 (ineligible).
    first = await add_members_to_rotation(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        targets=[u2],
    )
    assert first.added_user_ids == (USER_2_ID,)
    assert first.active_character_names == {USER_2_ID: "CharTwo"}

    batch = await add_members_to_rotation(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        targets=[u2, u3, u4],
    )
    assert batch.added_user_ids == (USER_3_ID,)
    assert batch.already_member_user_ids == (USER_2_ID,)
    assert len(batch.ineligible_members) == 1
    assert batch.ineligible_members[0].user_id == USER_4_ID
    u3.add_roles.assert_awaited_once()
    await wait_for_classicrank_warmups()
    assert warmup_mock.await_count == 2
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_MEMBER_ADDED
    assert metric_mock.call_args.kwargs["delta"] == 1

    # Remove departed or current user by ID.
    removed = await remove_member_from_rotation(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        target=USER_3_ID,
    )
    assert removed.removed_user_id == USER_3_ID
    assert removed.self_removed is False
    u3.remove_roles.assert_awaited_once()
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_MEMBER_REMOVED

    # Removing a bot or non-member fails cleanly.
    bot_user = make_member(user_id=BOT_ID, bot=True)
    with pytest.raises(RotationError) as bot_err:
        await remove_member_from_rotation(
            ctx=ctx,
            actor=admin,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            target=bot_user,
        )
    assert bot_err.value.code == RotationErrorCode.BOT_TARGET

    with pytest.raises(RotationError) as not_mem_err:
        await remove_member_from_rotation(
            ctx=ctx,
            actor=admin,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            target=USER_4_ID,
        )
    assert not_mem_err.value.code == RotationErrorCode.TARGET_NOT_MEMBER


async def test_load_rotation_members_page_uses_cached_classicrank(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,), display_name="AdminUser")
    u2 = make_member(user_id=USER_2_ID, display_name="PlayerTwo")
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, u2], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    await create_server_rotation(
        ctx=ctx,
        creator=admin,
        channel=ch1,
        name="Henesys",
        alias="hene",
    )
    seed_eligible_user(store=store, user_id=USER_2_ID, character_name="NightLord", curr_time=NOW)
    store.classicrank_by_key["nightlord"] = ClassicRankCharacterRecord(
        world="windia",
        name="NightLord",
        normalized_name="nightlord",
        display_name="NightLord",
        level=165,
        job="Night Lord",
        fame=100,
        fetched_at=NOW,
    )
    await join_server_rotation(ctx=ctx, actor=u2, rotation=RotationRef.by_channel(CHANNEL_ID_1))

    page_data = await load_rotation_members_page(ctx=ctx, rotation=RotationRef.by_alias("hene"))
    assert len(page_data.entries) == 1
    entry = page_data.entries[0]
    assert entry.display_name == "PlayerTwo"
    assert entry.character_name == "NightLord"
    assert entry.character_job == "Night Lord"
    assert entry.character_level == 165
    assert store.classicrank_query_calls[0]["use_cache"] is True
