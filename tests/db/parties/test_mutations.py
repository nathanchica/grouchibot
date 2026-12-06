import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.errors import DuplicateRecordError
from db.models import Party, PartyMember
from db.parties.members import create_party_member
from db.parties.mutations import create_party, delete_party, update_party
from db.parties.queries import get_party_by_id
from db.parties.types import DEFAULT_CAS_MAX_ATTEMPTS
from tests.db.parties.fake_collection import InMemoryPartiesCollection, mock_parties_db


async def test_create_update_and_delete_party():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    created = await create_party(
        db=db,
        server_id=" 111 ",
        name="  Hard   Lucid ",
        alias="  LUCID1 ",
        category="boss",
        creator_id=" 222 ",
        access="private",
        description="  Min 260+ ",
        creator_bio=" Bishop ",
        role_id=" 777888 ",
        now=t0,
    )
    assert created.id is not None
    assert created.server_id == "111"
    assert created.name == "Hard Lucid"
    assert created.alias == "lucid1"
    assert created.category == PartyCategory.BOSS
    assert created.access == PartyAccess.PRIVATE
    assert created.description == "Min 260+"
    assert created.role_id == "777888"
    assert created.leader_ids == ["222"]
    assert created.created_by == "222"
    assert len(created.members) == 1
    assert created.members[0].bio == "Bishop"
    assert created.members[0].membership_type == PartyMembershipType.PERMANENT

    # Duplicate (server_id, alias) rejected; same alias on another server allowed
    with pytest.raises(DuplicateRecordError, match="already exists"):
        await create_party(
            db=db,
            server_id="111",
            name="Other",
            alias="lucid1",
            category=PartyCategory.BOSS,
            creator_id="333",
            now=t0,
        )
    other_server = await create_party(
        db=db,
        server_id="999",
        name="Other Server Lucid",
        alias="lucid1",
        category=PartyCategory.BOSS,
        creator_id="333",
        now=t0,
    )
    assert other_server.server_id == "999"

    # Update metadata, clear description, keep own alias, reject colliding alias
    await create_party(
        db=db,
        server_id="111",
        name="Training",
        alias="train1",
        category=PartyCategory.TRAINING,
        creator_id="333",
        now=t0,
    )
    t1 = t0 + timedelta(minutes=1)
    updated = await update_party(
        db=db,
        party_id=created.id,
        server_id="111",
        name="  Chaos   Lucid ",
        alias="LUCID1",
        category="training",
        access="public",
        description="   ",
        role_id=" 999000 ",
        now=t1,
    )
    assert updated is not None
    assert updated.name == "Chaos Lucid"
    assert updated.alias == "lucid1"
    assert updated.category == PartyCategory.TRAINING
    assert updated.access == PartyAccess.PUBLIC
    assert updated.description is None
    assert updated.role_id == "999000"
    assert updated.updated_at == t1

    unchanged = await update_party(db=db, party_id=created.id, server_id="111", now=t1 + timedelta(seconds=5))
    assert unchanged == updated

    with pytest.raises(DuplicateRecordError, match="train1"):
        await update_party(db=db, party_id=created.id, server_id="111", alias="train1", now=t1)

    # Delete party (wrong server returns None, right server removes & returns Party)
    assert await delete_party(db=db, party_id=created.id, server_id="999") is None
    deleted = await delete_party(db=db, party_id=created.id, server_id="111")
    assert deleted == updated
    assert await get_party_by_id(db=db, party_id=created.id, server_id="111") is None


async def test_party_cas_retries_concurrent_delete_and_exhaustion():
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    oid = ObjectId()
    base_doc = Party(
        _id=oid,
        server_id="111",
        name="CAS Party",
        alias="cas1",
        category=PartyCategory.OTHER,
        leader_ids=["u1"],
        members=[PartyMember(user_id="u1", joined_at=t0)],
        created_by="u1",
        created_at=t0,
        updated_at=t0,
    ).to_dict()

    # 1. Retry succeeds on second attempt after concurrent modification
    updated_doc = copy.deepcopy(base_doc)
    updated_doc["members"].append(PartyMember(user_id="u2", joined_at=t0 + timedelta(seconds=5)).to_dict())
    updated_doc["updated_at"] = t0 + timedelta(seconds=5)

    col = MagicMock()
    col.find_one = AsyncMock(side_effect=[base_doc, base_doc])
    col.find_one_and_update = AsyncMock(side_effect=[None, updated_doc])
    res = await create_party_member(
        db=mock_parties_db(col),
        party_id=oid,
        server_id="111",
        user_id="u2",
        now=t0 + timedelta(seconds=5),
    )
    assert res is not None and [m.user_id for m in res.members] == ["u1", "u2"]
    assert col.find_one_and_update.await_count == 2

    # 2. Party deleted concurrently mid-CAS returns None
    col.find_one = AsyncMock(side_effect=[base_doc, None])
    col.find_one_and_update = AsyncMock(return_value=None)
    assert (
        await create_party_member(
            db=mock_parties_db(col),
            party_id=oid,
            server_id="111",
            user_id="u2",
            now=t0 + timedelta(seconds=5),
        )
        is None
    )

    # 3. Exhausting max attempts raises RuntimeError
    col.find_one = AsyncMock(return_value=base_doc)
    col.find_one_and_update = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="concurrent modifications"):
        await create_party_member(
            db=mock_parties_db(col),
            party_id=oid,
            server_id="111",
            user_id="u2",
            now=t0 + timedelta(seconds=5),
        )
    assert col.find_one_and_update.await_count == DEFAULT_CAS_MAX_ATTEMPTS


async def test_party_cas_detects_same_millisecond_metadata_edit_and_merges():
    col = InMemoryPartiesCollection()
    db = mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Old Name",
        alias="meta1",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    assert party.id is not None

    # Simulate another update_party(name="New Name", now=t0) committing right after the initial read
    # at the exact same millisecond `t0`, before this update_party(description="New Desc", now=t0) writes.
    original_find_one = col.find_one
    injected = False

    async def interleaving_find_one(filt: dict[str, Any], projection: dict[str, Any] | None = None):
        nonlocal injected
        result = await original_find_one(filt, projection)
        if not injected and result is not None:
            injected = True
            col.find_one = original_find_one  # type: ignore[method-assign]
            await update_party(
                db=db,
                party_id=party.id,  # type: ignore[arg-type]
                server_id="111",
                name="New Name",
                now=t0,
            )
        return result

    col.find_one = interleaving_find_one  # type: ignore[method-assign]

    merged = await update_party(
        db=db,
        party_id=party.id,
        server_id="111",
        description="New Desc",
        now=t0,
    )
    assert merged is not None
    assert merged.name == "New Name"
    assert merged.description == "New Desc"
    assert merged.updated_at == t0

    # Verify CAS filter includes all mutable metadata fields on update_party
    mock_col = MagicMock()
    base_doc = merged.to_dict()
    updated_doc = {**base_doc, "alias": "meta2"}
    mock_col.find_one = AsyncMock(return_value=base_doc)
    mock_col.find_one_and_update = AsyncMock(return_value=updated_doc)
    await update_party(db=mock_parties_db(mock_col), party_id=party.id, server_id="111", alias="meta2", now=t0)
    cas_filter = mock_col.find_one_and_update.await_args.args[0]
    assert cas_filter == {
        "_id": party.id,
        "server_id": "111",
        "name": "New Name",
        "alias": "meta1",
        "category": "boss",
        "access": "public",
        "description": "New Desc",
        "role_id": None,
        "leader_ids": ["u1"],
        "members": base_doc["members"],
        "updated_at": t0,
    }
