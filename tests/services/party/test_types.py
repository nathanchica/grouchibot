import dataclasses
from datetime import UTC, datetime
from uuid import UUID, uuid4

import discord
import pytest

from services.party.types import (
    ALLOWED_PARTY_CHANNEL_TYPES,
    DEFAULT_PARTY_LOCKS,
    PartyActionContext,
    PartyChannelEditContext,
    PartyRef,
    UpdatePartyChannelResult,
)
from tests.factories import make_party
from utils.lock import KeyedAsyncLock


def test_party_ref_and_action_context_validation() -> None:
    party_uuid = uuid4()
    by_oid = PartyRef.by_id(party_uuid)
    assert by_oid.party_id == party_uuid
    assert by_oid.alias is None

    by_str = PartyRef.by_id(str(party_uuid))
    assert by_str.party_id == party_uuid
    assert by_str.alias is None

    direct_str = PartyRef(party_id=str(party_uuid))  # type: ignore[arg-type]
    assert direct_str.party_id == party_uuid
    assert direct_str.alias is None

    by_alias = PartyRef.by_alias("  ZAK ")
    assert by_alias.party_id is None
    assert by_alias.alias == "  ZAK "

    with pytest.raises(ValueError, match="Exactly one"):
        PartyRef()
    with pytest.raises(ValueError, match="Exactly one"):
        PartyRef(party_id=party_uuid, alias="zak")
    with pytest.raises(ValueError, match="valid UUID"):
        PartyRef.by_id("not-a-uuid")
    with pytest.raises(ValueError, match="valid UUID"):
        PartyRef(party_id="not-a-uuid")  # type: ignore[arg-type]

    default_ctx = PartyActionContext(guild_id=123)
    assert default_ctx.locks is DEFAULT_PARTY_LOCKS

    custom_locks: KeyedAsyncLock[tuple[int, str]] = KeyedAsyncLock()
    custom_ctx = PartyActionContext(guild_id=123, locks=custom_locks)
    assert custom_ctx.locks is custom_locks

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    updated_ctx = custom_ctx.with_curr_time(curr_time=t0)
    assert isinstance(updated_ctx, PartyActionContext)
    assert updated_ctx.curr_time == t0
    assert updated_ctx.locks is custom_locks
    assert custom_ctx.curr_time is None

    fixed_uuid = UUID("12345678-1234-5678-1234-567812345678")
    assert PartyRef.by_id(fixed_uuid).party_id == fixed_uuid
    assert PartyRef.by_id(str(fixed_uuid)).party_id == fixed_uuid
    assert PartyRef(party_id=str(fixed_uuid)).party_id == fixed_uuid  # type: ignore[arg-type]


def test_party_channel_types_and_dtos() -> None:
    expected_types = (
        discord.ChannelType.text,
        discord.ChannelType.public_thread,
        discord.ChannelType.private_thread,
    )
    assert isinstance(ALLOWED_PARTY_CHANNEL_TYPES, tuple)
    assert expected_types == ALLOWED_PARTY_CHANNEL_TYPES

    party = make_party(alias="chan", channel_id=555)
    edit_ctx = PartyChannelEditContext(party=party)
    assert edit_ctx.party is party
    assert edit_ctx.role_warnings == ()

    result = UpdatePartyChannelResult(
        party=party,
        previous_channel_id=None,
        changed=True,
        role_warnings=("role_missing",),
    )
    assert result.party is party
    assert result.previous_channel_id is None
    assert result.changed is True
    assert result.role_warnings == ("role_missing",)

    with pytest.raises(dataclasses.FrozenInstanceError):
        edit_ctx.party = party  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.changed = False  # type: ignore[misc]
