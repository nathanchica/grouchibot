from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from data.party.constants import PartyAccess, PartyCategory, PartyKind
from services.context import GuildContext
from services.party.errors import PartyError
from services.party.types import PartyAvailabilityResult, PartyRef, PartySummary
from services.rotation import availability as rotation_availability
from services.rotation.availability import load_rotation_availability
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.rotations import create_server_rotation
from services.rotation.types import CreateRotationInput
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    CHANNEL_ID_1,
    CHANNEL_ID_2,
    GUILD_ID,
    USER_2_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    patch_rotation_data_layer,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_load_rotation_availability_delegates_and_translates_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,), display_name="AdminUser")
    u2 = make_member(user_id=USER_2_ID, display_name="PlayerTwo")
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, u2], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    created = (
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=ch1,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )
    ).rotation

    # Unbound channel or standard-party channel raises CHANNEL_NOT_BOUND.
    store.add_standard_party(server_id=GUILD_ID, alias="std1", channel_id=CHANNEL_ID_2)
    with pytest.raises(RotationError) as unbound_err:
        await load_rotation_availability(ctx=ctx, requester=u2, channel_id=CHANNEL_ID_2)
    assert unbound_err.value.code == RotationErrorCode.CHANNEL_NOT_BOUND

    # Bound rotation channel delegates to load_party_availability(..., expected_party_kind=PartyKind.ROTATION).
    expected_result = PartyAvailabilityResult(
        summary=PartySummary(
            party_id=created.id,
            server_id=GUILD_ID,
            name="Henesys",
            alias="hene",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PUBLIC,
            description=None,
            leader_ids=(ADMIN_ID,),
            member_count=0,
            channel_id=CHANNEL_ID_1,
            party_kind=PartyKind.ROTATION,
        ),
        target_utc=NOW,
        is_now=True,
    )
    avail_mock = AsyncMock(return_value=expected_result)
    monkeypatch.setattr(rotation_availability, "load_party_availability", avail_mock)

    avail = await load_rotation_availability(ctx=ctx, requester=u2, channel_id=CHANNEL_ID_1, raw_when="now")
    assert avail is expected_result
    assert avail_mock.await_args.kwargs["expected_party_kind"] is PartyKind.ROTATION
    assert avail_mock.await_args.kwargs["party"] == PartyRef.by_id(created.id)

    # Stale cache race (PARTY_NOT_FOUND) translates to CHANNEL_NOT_BOUND.
    monkeypatch.setattr(
        rotation_availability,
        "load_party_availability",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(created.id))),
    )
    with pytest.raises(RotationError) as stale_err:
        await load_rotation_availability(ctx=ctx, requester=u2, channel_id=CHANNEL_ID_1)
    assert stale_err.value.code == RotationErrorCode.CHANNEL_NOT_BOUND
