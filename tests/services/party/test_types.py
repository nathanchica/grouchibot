from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from bson import ObjectId

from services.party.types import DEFAULT_PARTY_LOCKS, PartyActionContext, PartyRef
from utils.lock import KeyedAsyncLock


def test_party_ref_and_action_context_validation() -> None:
    oid = ObjectId()
    by_oid = PartyRef.by_id(oid)
    assert by_oid.party_id == oid
    assert by_oid.alias is None

    by_str = PartyRef.by_id(str(oid))
    assert by_str.party_id == oid
    assert by_str.alias is None

    direct_str = PartyRef(party_id=str(oid))  # type: ignore[arg-type]
    assert direct_str.party_id == oid
    assert direct_str.alias is None

    by_alias = PartyRef.by_alias("  ZAK ")
    assert by_alias.party_id is None
    assert by_alias.alias == "  ZAK "

    with pytest.raises(ValueError, match="Exactly one"):
        PartyRef()
    with pytest.raises(ValueError, match="Exactly one"):
        PartyRef(party_id=oid, alias="zak")
    with pytest.raises(ValueError, match="valid ObjectId"):
        PartyRef.by_id("not-an-object-id")
    with pytest.raises(ValueError, match="valid ObjectId"):
        PartyRef(party_id="not-an-object-id")  # type: ignore[arg-type]

    db = MagicMock()
    default_ctx = PartyActionContext(db=db, guild_id=123)
    assert default_ctx.locks is DEFAULT_PARTY_LOCKS

    custom_locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
    custom_ctx = PartyActionContext(db=db, guild_id=123, locks=custom_locks)
    assert custom_ctx.locks is custom_locks

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    updated_ctx = custom_ctx.with_now(now=t0)
    assert isinstance(updated_ctx, PartyActionContext)
    assert updated_ctx.now == t0
    assert updated_ctx.locks is custom_locks
    assert custom_ctx.now is None

    party_uuid = UUID("12345678-1234-5678-1234-567812345678")
    assert PartyRef.by_id(party_uuid).party_id == party_uuid
    assert PartyRef.by_id(str(party_uuid)).party_id == party_uuid
    assert PartyRef(party_id=str(party_uuid)).party_id == party_uuid  # type: ignore[arg-type]
