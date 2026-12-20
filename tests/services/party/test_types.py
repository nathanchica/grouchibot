import dataclasses
from datetime import UTC, datetime
from uuid import UUID, uuid4

import discord
import pytest

from services.errors import CommonErrorCode
from services.party.errors import PartyError, PartyErrorContext
from services.party.types import (
    ALLOWED_PARTY_CHANNEL_TYPES,
    DEFAULT_PARTY_LOCKS,
    PartyActionContext,
    PartyByAlias,
    PartyById,
    PartyChannelEditContext,
    PartyRef,
    UpdatePartyChannelResult,
)
from tests.factories import make_party
from utils.lock import KeyedAsyncLock


def test_party_ref_and_action_context_validation() -> None:
    party_uuid = uuid4()
    by_oid: PartyRef = PartyById(party_uuid)
    assert isinstance(by_oid, PartyById)
    assert by_oid.party_id == party_uuid

    by_alias: PartyRef = PartyByAlias("  ZAK ")
    assert isinstance(by_alias, PartyByAlias)
    assert by_alias.alias == "  ZAK "

    with pytest.raises(dataclasses.FrozenInstanceError):
        by_oid.party_id = uuid4()  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        by_alias.alias = "other"  # type: ignore[misc]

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
    assert PartyById(fixed_uuid).party_id == fixed_uuid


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


def test_party_error_guild_only_context() -> None:
    err = PartyError.guild_only()
    assert err.code is CommonErrorCode.GUILD_ONLY
    assert err.context == PartyErrorContext()
