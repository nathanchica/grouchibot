import copy
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pymongo
import pytest
from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_PARTIES, PARTY_MAX_MEMBERS, PartyAccess, PartyCategory, PartyMembershipType
from db.errors import DuplicateRecordError, PartyCapacityError
from db.models import Party, PartyMember
from db.parties import (
    DEFAULT_CAS_MAX_ATTEMPTS,
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    AddPartyMembersResult,
    DeleteExpiredMembersResult,
    DeletePartyMemberResult,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    UpdatePartyHostResult,
    UpdatePartyMemberResult,
    add_party_members,
    create_party,
    create_party_member,
    delete_expired_members,
    delete_party,
    delete_party_expired_members,
    delete_party_member,
    get_party_autocomplete_candidates,
    get_party_by_alias,
    get_party_by_id,
    get_party_members_page,
    get_server_parties_page,
    select_next_host,
    update_party,
    update_party_host,
    update_party_member,
)
from db.validators import ensure_utc_datetime


def _normalize_compare_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return ensure_utc_datetime(value)
    if isinstance(value, list):
        return [_normalize_compare_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _normalize_compare_value(v) for k, v in value.items()}
    return value


def _matches_expr(doc_val: Any, cond: Any) -> bool:
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        for op, target in cond.items():
            if op == "$type":
                if target == "date" and not isinstance(doc_val, datetime):
                    return False
            elif op == "$lte":
                if not isinstance(doc_val, datetime) or _normalize_compare_value(doc_val) > _normalize_compare_value(
                    target
                ):
                    return False
            elif op == "$gt":
                if not isinstance(doc_val, datetime) or _normalize_compare_value(doc_val) <= _normalize_compare_value(
                    target
                ):
                    return False
            elif op == "$regex":
                if not isinstance(doc_val, str) or re.search(target, doc_val) is None:
                    return False
            else:
                raise AssertionError(f"Unsupported operator in fake collection: {op}")
        return True
    return _normalize_compare_value(doc_val) == _normalize_compare_value(cond)


def _matches_filter(doc: dict[str, Any], filt: dict[str, Any]) -> bool:
    for key, cond in filt.items():
        if key == "$or":
            if not any(_matches_filter(doc, branch) for branch in cond):
                return False
            continue
        if key == "members.expires_at":
            members = doc.get("members", [])
            if not any(_matches_expr(m.get("expires_at"), cond) for m in members):
                return False
            continue
        if key == "members" and isinstance(cond, dict) and "$elemMatch" in cond:
            members = doc.get("members", [])
            if not any(_matches_filter(m, cond["$elemMatch"]) for m in members):
                return False
            continue
        if not _matches_expr(doc.get(key), cond):
            return False
    return True


def _apply_projection(doc: dict[str, Any], projection: dict[str, Any] | None) -> dict[str, Any]:
    copied = copy.deepcopy(doc)
    if projection is None:
        return copied
    projected: dict[str, Any] = {}
    if projection.get("_id", 1):
        projected["_id"] = copied["_id"]
    for field in projection:
        if field == "_id":
            continue
        if field == "members.expires_at":
            projected["members"] = [{"expires_at": m.get("expires_at")} for m in copied.get("members", [])]
        elif field in copied:
            projected[field] = copied[field]
    return projected


class _InMemoryCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, key: str, direction: int = pymongo.ASCENDING) -> "_InMemoryCursor":
        reverse = direction == pymongo.DESCENDING
        self._docs = sorted(self._docs, key=lambda d: d.get(key, ""), reverse=reverse)
        return self

    def skip(self, count: int) -> "_InMemoryCursor":
        self._docs = self._docs[count:]
        return self

    def limit(self, count: int) -> "_InMemoryCursor":
        self._docs = self._docs[:count]
        return self

    def __aiter__(self) -> "_InMemoryCursor":
        self._iter = iter(self._docs)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._iter)
        except StopIteration as err:
            raise StopAsyncIteration from err


class _InMemoryPartiesCollection:
    """In-memory fake Motor collection simulating MongoDB unique indexes, CAS updates, and $size/$slice."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []
        self.find_queries: list[dict[str, Any]] = []
        self.aggregate_pipelines: list[list[dict[str, Any]]] = []

    def _has_duplicate_alias(self, *, server_id: str, alias: str, exclude_id: ObjectId | None = None) -> bool:
        return any(d["server_id"] == server_id and d["alias"] == alias and d["_id"] != exclude_id for d in self.docs)

    async def insert_one(self, doc: dict[str, Any]) -> MagicMock:
        stored = copy.deepcopy(doc)
        oid = stored.get("_id") or ObjectId()
        stored["_id"] = oid
        if self._has_duplicate_alias(server_id=stored["server_id"], alias=stored["alias"]):
            raise DuplicateKeyError("E11000 duplicate key error collection: parties index: uniq_server_alias")
        self.docs.append(stored)
        return MagicMock(inserted_id=oid)

    async def find_one(self, filt: dict[str, Any], projection: dict[str, Any] | None = None) -> dict[str, Any] | None:
        self.find_queries.append(copy.deepcopy(filt))
        for doc in self.docs:
            if _matches_filter(doc, filt):
                return _apply_projection(doc, projection)
        return None

    async def find_one_and_update(
        self,
        filt: dict[str, Any],
        update: dict[str, Any],
        *,
        return_document: ReturnDocument = ReturnDocument.AFTER,
    ) -> dict[str, Any] | None:
        for idx, doc in enumerate(self.docs):
            if not _matches_filter(doc, filt):
                continue
            updated = copy.deepcopy(doc)
            if "$set" in update:
                for key, val in update["$set"].items():
                    updated[key] = copy.deepcopy(val)
            if self._has_duplicate_alias(
                server_id=updated["server_id"],
                alias=updated["alias"],
                exclude_id=updated["_id"],
            ):
                raise DuplicateKeyError("E11000 duplicate key error collection: parties index: uniq_server_alias")
            self.docs[idx] = updated
            return copy.deepcopy(updated if return_document == ReturnDocument.AFTER else doc)
        return None

    async def find_one_and_delete(self, filt: dict[str, Any]) -> dict[str, Any] | None:
        for idx, doc in enumerate(self.docs):
            if _matches_filter(doc, filt):
                removed = self.docs.pop(idx)
                return copy.deepcopy(removed)
        return None

    async def count_documents(self, filt: dict[str, Any]) -> int:
        return sum(1 for doc in self.docs if _matches_filter(doc, filt))

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None) -> _InMemoryCursor:
        self.find_queries.append(copy.deepcopy(filt))
        matched = [_apply_projection(doc, projection) for doc in self.docs if _matches_filter(doc, filt)]
        return _InMemoryCursor(matched)

    def aggregate(self, pipeline: list[dict[str, Any]]) -> _InMemoryCursor:
        self.aggregate_pipelines.append(copy.deepcopy(pipeline))
        match_stage = pipeline[0]["$match"]
        project_stage = pipeline[1]["$project"]
        results: list[dict[str, Any]] = []
        for doc in self.docs:
            if not _matches_filter(doc, match_stage):
                continue
            members = doc.get("members", [])
            slice_spec = project_stage["members"]["$slice"]
            skip, limit = slice_spec[1], slice_spec[2]
            filter_cond = project_stage["has_expired"]["$gt"][0]["$size"]["$filter"]["cond"]["$and"]
            cutoff = _normalize_compare_value(filter_cond[1]["$lte"][1])
            has_expired = any(
                m.get("expires_at") is not None and _normalize_compare_value(m["expires_at"]) <= cutoff for m in members
            )
            results.append(
                {
                    "_id": doc["_id"],
                    "server_id": doc["server_id"],
                    "name": doc["name"],
                    "alias": doc["alias"],
                    "category": doc["category"],
                    "access": doc["access"],
                    "description": doc.get("description"),
                    "host_id": doc.get("host_id"),
                    "members": copy.deepcopy(members[skip : skip + limit]),
                    "total_members": len(members),
                    "has_expired": has_expired,
                }
            )
        return _InMemoryCursor(results)


def _mock_parties_db(collection: Any) -> MagicMock:
    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: collection if name == COLLECTION_PARTIES else MagicMock()
    return mock_db


def test_select_next_host_precedence():
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 1, 10, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 1, 10, 10, 0, tzinfo=UTC)
    exp = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    temp_early = PartyMember(
        user_id="temp1",
        membership_type=PartyMembershipType.TEMPORARY,
        joined_at=t1,
        expires_at=exp,
    )
    perm_mid = PartyMember(user_id="perm1", membership_type=PartyMembershipType.PERMANENT, joined_at=t2)
    perm_late = PartyMember(user_id="perm2", membership_type=PartyMembershipType.PERMANENT, joined_at=t3)
    temp_mid = PartyMember(user_id="temp2", membership_type=PartyMembershipType.TEMPORARY, joined_at=t2, expires_at=exp)

    assert select_next_host(members=[], current_host_id="perm1") is None
    assert select_next_host(members=[temp_early, perm_mid, perm_late], current_host_id="perm2") == "perm2"
    assert select_next_host(members=[temp_early, perm_mid, perm_late], current_host_id="missing") == "perm1"
    assert select_next_host(members=[temp_early, temp_mid], current_host_id=None) == "temp1"


async def test_create_lookup_update_and_delete_party():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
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
        now=t0,
    )
    assert created.id is not None
    assert created.server_id == "111"
    assert created.name == "Hard Lucid"
    assert created.alias == "lucid1"
    assert created.category == PartyCategory.BOSS
    assert created.access == PartyAccess.PRIVATE
    assert created.description == "Min 260+"
    assert created.host_id == "222"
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

    # Lookup by alias (case-insensitive) & by ID
    by_alias = await get_party_by_alias(db=db, server_id="111", alias="  LuCiD1 ")
    assert by_alias == created
    assert await get_party_by_alias(db=db, server_id="111", alias="create") is None
    assert await get_party_by_id(db=db, party_id=created.id, server_id="111") == created
    assert await get_party_by_id(db=db, party_id=str(created.id), server_id="999") is None

    with pytest.raises(ValueError, match="party_id"):
        await get_party_by_id(db=db, party_id="not-an-objectid")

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
        now=t1,
    )
    assert updated is not None
    assert updated.name == "Chaos Lucid"
    assert updated.alias == "lucid1"
    assert updated.category == PartyCategory.TRAINING
    assert updated.access == PartyAccess.PUBLIC
    assert updated.description is None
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


async def test_create_add_update_delete_party_members_host_and_empty_recovery():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        creator_id="u1",
        now=t0,
    )
    assert party.id is not None

    # Temporary member creation + duplicate active member rejected
    t1 = t0 + timedelta(minutes=1)
    exp1 = t0 + timedelta(minutes=30)
    party = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        bio="  NL   Lv 250 ",
        expires_at=exp1,
        now=t1,
    )
    assert party is not None
    assert [m.user_id for m in party.members] == ["u1", "u2"]
    assert party.members[1].bio == "NL Lv 250"
    assert party.members[1].expires_at == exp1

    with pytest.raises(DuplicateRecordError, match="already a member"):
        await create_party_member(db=db, party_id=party.id, server_id="111", user_id="u2", now=t1)

    with pytest.raises(ValueError, match="cannot have expires_at"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.PERMANENT,
            expires_at=exp1,
            now=t1,
        )

    with pytest.raises(ValueError, match="must have expires_at"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=None,
            now=t1,
        )

    with pytest.raises(ValueError, match="future"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u3",
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=t1,
            now=t1,
        )

    # Bulk add deduplicates and skips active members
    t2 = t0 + timedelta(minutes=2)
    add_res = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u2", "u3", "u4", "u3"],
        now=t2,
    )
    assert add_res == AddPartyMembersResult(
        party=add_res.party,  # type: ignore[union-attr]
        added_user_ids=("u3", "u4"),
        skipped_user_ids=("u2",),
    )
    assert [m.user_id for m in add_res.party.members] == ["u1", "u2", "u3", "u4"]

    no_op_add = await add_party_members(db=db, party_id=party.id, server_id="111", user_ids=["u1", "u3"], now=t2)
    assert no_op_add is not None and no_op_add.added_user_ids == () and no_op_add.skipped_user_ids == ("u1", "u3")

    # Member update: edit bio and upgrade temporary -> permanent
    t3 = t0 + timedelta(minutes=3)
    self_res = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        bio="  Bishop Main  ",
        upgrade_to_permanent=True,
        now=t3,
    )
    assert self_res == UpdatePartyMemberResult(
        party=self_res.party,  # type: ignore[union-attr]
        found=True,
        upgraded=True,
    )
    u2_member = next(m for m in self_res.party.members if m.user_id == "u2")
    assert u2_member.membership_type == PartyMembershipType.PERMANENT
    assert u2_member.expires_at is None
    assert u2_member.bio == "Bishop Main"

    # Re-upgrading permanent member is idempotent (`upgraded=False`)
    self_again = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u2",
        upgrade_to_permanent=True,
        now=t3,
    )
    assert self_again is not None and self_again.found is True and self_again.upgraded is False

    # Missing user in member update
    self_missing = await update_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="nobody",
        bio="hello",
        now=t3,
    )
    assert self_missing is not None and self_missing.found is False and self_missing.upgraded is False

    # Manual host reassignment & no-op & non-member rejection
    t4 = t0 + timedelta(minutes=4)
    host_res = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="u3", now=t4)
    assert host_res == UpdatePartyHostResult(
        party=host_res.party,  # type: ignore[union-attr]
        target_is_member=True,
        changed=True,
        previous_host_id="u1",
    )
    assert host_res.party.host_id == "u3"

    host_noop = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="u3", now=t4)
    assert host_noop is not None and host_noop.target_is_member is True and host_noop.changed is False

    host_bad = await update_party_host(db=db, party_id=party.id, server_id="111", new_host_id="stranger", now=t4)
    assert host_bad is not None and host_bad.target_is_member is False and host_bad.party.host_id == "u3"

    # Host deleted -> auto-reassigns to earliest-joined permanent member (u1)
    t5 = t0 + timedelta(minutes=5)
    rem_host = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_host == DeletePartyMemberResult(
        party=rem_host.party,  # type: ignore[union-attr]
        deleted=True,
        previous_host_id="u3",
        new_host_id="u1",
    )

    # Delete non-member
    rem_none = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u3", now=t5)
    assert rem_none is not None and rem_none.deleted is False

    # Delete all remaining members -> empty party persists with host_id = None
    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u1", now=t5)
    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u2", now=t5)
    emptied = await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u4", now=t5)
    assert emptied is not None
    assert emptied.deleted is True
    assert emptied.previous_host_id == "u4"
    assert emptied.new_host_id is None
    assert emptied.party.members == []
    assert emptied.party.host_id is None

    # Empty party recovery via create_party_member and add_party_members
    t6 = t0 + timedelta(minutes=6)
    recovered = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="u5",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t6 + timedelta(minutes=30),
        now=t6,
    )
    assert recovered is not None
    assert recovered.host_id == "u5"

    await delete_party_member(db=db, party_id=party.id, server_id="111", user_id="u5", now=t6)
    recovered_add = await add_party_members(db=db, party_id=party.id, server_id="111", user_ids=["u6", "u7"], now=t6)
    assert recovered_add is not None
    assert recovered_add.party.host_id == "u6"


async def test_delete_expired_members_on_read_and_bulk_cleanup():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # Party 1: creator u1 leaves so temp member u2 becomes host, then u2 expires leaving temp u3
    p1 = await create_party(
        db=db,
        server_id="111",
        name="Party One",
        alias="p1",
        category=PartyCategory.OTHER,
        creator_id="u1",
        now=t0,
    )
    assert p1.id is not None
    await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t0 + timedelta(minutes=1),
    )
    await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u3",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=20),
        now=t0 + timedelta(minutes=2),
    )
    rem = await delete_party_member(db=db, party_id=p1.id, server_id="111", user_id="u1", now=t0 + timedelta(minutes=3))
    assert rem is not None and rem.new_host_id == "u2"

    # Before expiration (t0 + 9m), delete_expired=True keeps both
    still_there = await get_party_by_alias(db=db, server_id="111", alias="p1", now=t0 + timedelta(minutes=9))
    assert still_there is not None and [m.user_id for m in still_there.members] == ["u2", "u3"]

    # With delete_expired=False at t0 + 10m, raw doc retains u2; with delete_expired=True, u2 is deleted and u3 hosts
    uncleaned = await get_party_by_id(
        db=db,
        party_id=p1.id,
        server_id="111",
        delete_expired=False,
        now=t0 + timedelta(minutes=10),
    )
    assert uncleaned is not None and [m.user_id for m in uncleaned.members] == ["u2", "u3"]

    cleaned_on_read = await get_party_by_alias(db=db, server_id="111", alias="p1", now=t0 + timedelta(minutes=10))
    assert cleaned_on_read is not None
    assert [m.user_id for m in cleaned_on_read.members] == ["u3"]
    assert cleaned_on_read.host_id == "u3"

    # Expired temp member u2 can immediately rejoin
    rejoined = await create_party_member(
        db=db,
        party_id=p1.id,
        server_id="111",
        user_id="u2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=40),
        now=t0 + timedelta(minutes=11),
    )
    assert rejoined is not None and [m.user_id for m in rejoined.members] == ["u3", "u2"]

    # Party 2 on another server also has an expiring member; bulk cleanup deletes both at t0 + 20m
    p2 = await create_party(
        db=db,
        server_id="222",
        name="Party Two",
        alias="p2",
        category=PartyCategory.MOVIE,
        creator_id="x1",
        now=t0,
    )
    assert p2.id is not None
    await create_party_member(
        db=db,
        party_id=p2.id,
        server_id="222",
        user_id="x2",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=15),
        now=t0 + timedelta(minutes=1),
    )

    cleanup = await delete_expired_members(db=db, now=t0 + timedelta(minutes=20))
    assert cleanup == DeleteExpiredMembersResult(parties_updated=2, members_deleted=2)
    assert col.find_queries[-1] == {"members.expires_at": {"$type": "date", "$lte": t0 + timedelta(minutes=20)}}

    p1_after = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_after is not None and p1_after.host_id == "u2" and [m.user_id for m in p1_after.members] == ["u2"]

    # Cleanup at t0 + 40m empties p1 completely (host_id=None)
    cleanup2 = await delete_expired_members(db=db, now=t0 + timedelta(minutes=40))
    assert cleanup2 == DeleteExpiredMembersResult(parties_updated=1, members_deleted=1)
    p1_empty = await get_party_by_id(db=db, party_id=p1.id, server_id="111", delete_expired=False)
    assert p1_empty is not None and p1_empty.host_id is None and p1_empty.members == []

    # Explicit single-party cleanup returns None if party missing
    assert await delete_party_expired_members(db=db, party_id=ObjectId(), server_id="111", now=t0) is None


async def test_get_server_parties_page_alphabetical_active_counts_and_clamping():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    empty_page = await get_server_parties_page(db=db, server_id="111", page=3, now=t0)
    assert empty_page == PartyListPage(
        entries=(),
        page=0,
        page_size=DEFAULT_PARTY_PAGE_SIZE,
        total_count=0,
        total_pages=1,
    )

    with pytest.raises(ValueError, match="page_size"):
        await get_server_parties_page(db=db, server_id="111", page_size=0)

    # Create 27 parties in reverse alphabetical order plus 1 on another server
    for idx in range(27, 0, -1):
        alias = f"p{idx:02d}"
        p = await create_party(
            db=db,
            server_id="111",
            name=f"Party {idx}",
            alias=alias,
            category=PartyCategory.BOSS if idx % 2 == 0 else PartyCategory.OTHER,
            access=PartyAccess.PRIVATE if idx == 1 else PartyAccess.PUBLIC,
            creator_id="u1",
            now=t0,
        )
        if idx == 1:
            assert p.id is not None
            await create_party_member(
                db=db,
                party_id=p.id,
                server_id="111",
                user_id="temp_expired",
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=t0 + timedelta(minutes=5),
                now=t0 + timedelta(minutes=1),
            )
    await create_party(
        db=db,
        server_id="999",
        name="Other Guild",
        alias="other1",
        category=PartyCategory.MOVIE,
        creator_id="u9",
        now=t0,
    )

    # Check active member count excludes temp_expired at t0 + 10m
    page0 = await get_server_parties_page(db=db, server_id="111", page=-2, now=t0 + timedelta(minutes=10))
    assert page0.page == 0
    assert page0.page_size == 25
    assert page0.total_count == 27
    assert page0.total_pages == 2
    assert len(page0.entries) == 25
    assert [entry.alias for entry in page0.entries] == [f"p{i:02d}" for i in range(1, 26)]
    assert page0.entries[0] == PartyListEntry(
        party_id=page0.entries[0].party_id,
        server_id="111",
        name="Party 1",
        alias="p01",
        category=PartyCategory.BOSS if 1 % 2 == 0 else PartyCategory.OTHER,
        access=PartyAccess.PRIVATE,
        member_count=1,
        host_id="u1",
    )

    page1 = await get_server_parties_page(db=db, server_id="111", page=99, now=t0 + timedelta(minutes=10))
    assert page1.page == 1
    assert [entry.alias for entry in page1.entries] == ["p26", "p27"]


async def test_get_party_members_page_uses_size_and_slice_with_lazy_pruning():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="page_size"):
        await get_party_members_page(db=db, party_id=ObjectId(), server_id="111", page_size=-1)

    assert await get_party_members_page(db=db, party_id=ObjectId(), server_id="111", now=t0) is None

    party = await create_party(
        db=db,
        server_id="111",
        name="Big Raid",
        alias="raid",
        category=PartyCategory.BOSS,
        creator_id="m00",
        now=t0,
    )
    assert party.id is not None

    await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"m{i:02d}" for i in range(1, 30)],
        now=t0 + timedelta(minutes=1),
    )

    # First page (25 members), then second page (5 members) via $size + $slice
    p0 = await get_party_members_page(db=db, party_id=party.id, server_id="111", page=0, now=t0 + timedelta(minutes=2))
    assert isinstance(p0, PartyMembersPage)
    assert p0.page == 0
    assert p0.total_count == 30
    assert p0.total_pages == 2
    assert [m.user_id for m in p0.members] == [f"m{i:02d}" for i in range(25)]

    p1 = await get_party_members_page(db=db, party_id=party.id, server_id="111", page=5, now=t0 + timedelta(minutes=2))
    assert p1 is not None
    assert p1.page == 1
    assert p1.total_count == 30
    assert p1.total_pages == 2
    assert [m.user_id for m in p1.members] == [f"m{i:02d}" for i in range(25, 30)]

    # Verify $size and $slice were emitted in the aggregation pipeline
    last_project = col.aggregate_pipelines[-1][1]["$project"]
    assert last_project["total_members"] == {"$size": "$members"}
    assert last_project["members"] == {"$slice": ["$members", 25, 25]}

    # Add an expiring temporary member, advance time past expiry, and verify expired-member cleanup triggers
    await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="temp_last",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=10),
        now=t0 + timedelta(minutes=3),
    )
    cleaned_page = await get_party_members_page(
        db=db,
        party_id=party.id,
        server_id="111",
        page=1,
        now=t0 + timedelta(minutes=15),
    )
    assert cleaned_page is not None
    assert cleaned_page.total_count == 30
    assert all(m.user_id != "temp_last" for m in cleaned_page.members)

    # Empty party returns 0 members, 1 page
    empty_p = await create_party(
        db=db,
        server_id="111",
        name="Empty",
        alias="empty",
        category=PartyCategory.OTHER,
        creator_id="solo",
        now=t0,
    )
    assert empty_p.id is not None
    await delete_party_member(
        db=db,
        party_id=empty_p.id,
        server_id="111",
        user_id="solo",
        now=t0 + timedelta(minutes=1),
    )
    empty_res = await get_party_members_page(db=db, party_id=empty_p.id, server_id="111", now=t0 + timedelta(minutes=2))
    assert empty_res is not None
    assert empty_res.members == ()
    assert empty_res.total_count == 0
    assert empty_res.total_pages == 1


async def test_get_party_autocomplete_candidates_scopes_prefix_and_cap():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # 30 parties starting with "ra" where user "u2" is member of 2 and host of 1 (plus 1 expired temp membership)
    for idx in range(30, 0, -1):
        alias = f"ra{idx:02d}"
        p = await create_party(
            db=db,
            server_id="111",
            name=f"Raid {idx}",
            alias=alias,
            category=PartyCategory.BOSS,
            creator_id="u2" if idx == 2 else "u1",
            now=t0,
        )
        assert p.id is not None
        if idx == 4:
            await add_party_members(db=db, party_id=p.id, server_id="111", user_ids=["u2"], now=t0)
        if idx == 6:
            await create_party_member(
                db=db,
                party_id=p.id,
                server_id="111",
                user_id="u2",
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=t0 + timedelta(minutes=5),
                now=t0 + timedelta(minutes=1),
            )
    await create_party(
        db=db,
        server_id="111",
        name="Movie Night",
        alias="movie1",
        category=PartyCategory.MOVIE,
        creator_id="u2",
        now=t0,
    )

    now_after_exp = t0 + timedelta(minutes=10)
    all_ra = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="  RA ",
        scope="all",
        limit=100,
        now=now_after_exp,
    )
    assert len(all_ra) == MAX_PARTY_AUTOCOMPLETE_RESULTS == 25
    assert [c.alias for c in all_ra] == [f"ra{i:02d}" for i in range(1, 26)]

    member_ra = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="ra",
        scope="member",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in member_ra] == ["ra02", "ra04"]

    host_all = await get_party_autocomplete_candidates(
        db=db,
        server_id="111",
        prefix="",
        scope="host",
        user_id="u2",
        now=now_after_exp,
    )
    assert [c.alias for c in host_all] == ["movie1", "ra02"]

    # Invalid prefix characters short-circuit without touching MongoDB
    query_count_before = len(col.find_queries)
    assert (
        await get_party_autocomplete_candidates(
            db=db,
            server_id="111",
            prefix="bad prefix!",
            now=now_after_exp,
        )
        == []
    )
    assert len(col.find_queries) == query_count_before

    with pytest.raises(ValueError, match="limit must be positive"):
        await get_party_autocomplete_candidates(db=db, server_id="111", limit=0)
    with pytest.raises(ValueError, match="Unsupported autocomplete scope"):
        await get_party_autocomplete_candidates(db=db, server_id="111", scope="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="user_id is required"):
        await get_party_autocomplete_candidates(db=db, server_id="111", scope="member")


async def test_party_cas_retries_concurrent_delete_and_exhaustion():
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    oid = ObjectId()
    base_doc = Party(
        _id=oid,
        server_id="111",
        name="CAS Party",
        alias="cas1",
        category=PartyCategory.OTHER,
        host_id="u1",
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
        db=_mock_parties_db(col),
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
            db=_mock_parties_db(col),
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
            db=_mock_parties_db(col),
            party_id=oid,
            server_id="111",
            user_id="u2",
            now=t0 + timedelta(seconds=5),
        )
    assert col.find_one_and_update.await_count == DEFAULT_CAS_MAX_ATTEMPTS


async def test_party_cas_detects_same_millisecond_metadata_edit_and_merges():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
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
    await update_party(db=_mock_parties_db(mock_col), party_id=party.id, server_id="111", alias="meta2", now=t0)
    cas_filter = mock_col.find_one_and_update.await_args.args[0]
    assert cas_filter == {
        "_id": party.id,
        "server_id": "111",
        "name": "New Name",
        "alias": "meta1",
        "category": "boss",
        "access": "public",
        "description": "New Desc",
        "host_id": "u1",
        "members": base_doc["members"],
        "updated_at": t0,
    }


async def test_party_member_capacity_limit_enforced_with_expired_cleanup():
    col = _InMemoryPartiesCollection()
    db = _mock_parties_db(col)
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    party = await create_party(
        db=db,
        server_id="111",
        name="Full Party",
        alias="cap1",
        category=PartyCategory.BOSS,
        creator_id="u0",
        now=t0,
    )
    assert party.id is not None

    # Fill to PARTY_MAX_MEMBERS - 1 (999) active permanent members + 1 expiring temp member = 1000
    add_998 = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=[f"u{i}" for i in range(1, PARTY_MAX_MEMBERS - 1)],
        now=t0 + timedelta(seconds=1),
    )
    assert add_998 is not None and len(add_998.party.members) == PARTY_MAX_MEMBERS - 1

    at_cap = await create_party_member(
        db=db,
        party_id=party.id,
        server_id="111",
        user_id="temp_slot",
        membership_type=PartyMembershipType.TEMPORARY,
        expires_at=t0 + timedelta(minutes=5),
        now=t0 + timedelta(seconds=2),
    )
    assert at_cap is not None and len(at_cap.members) == PARTY_MAX_MEMBERS == 1000

    # At 1000 active members, new join or bulk add of new user fails with PartyCapacityError
    with pytest.raises(PartyCapacityError) as cap_exc:
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="overflow_1",
            now=t0 + timedelta(minutes=1),
        )
    assert cap_exc.value.max_members == PARTY_MAX_MEMBERS
    assert cap_exc.value.current_count == PARTY_MAX_MEMBERS
    assert cap_exc.value.requested_count == 1

    # Duplicate check still takes precedence over capacity when user is already a member
    with pytest.raises(DuplicateRecordError, match="already a member"):
        await create_party_member(
            db=db,
            party_id=party.id,
            server_id="111",
            user_id="u1",
            now=t0 + timedelta(minutes=1),
        )

    # Bulk add containing only existing members still succeeds as a no-op at capacity
    noop_at_cap = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "u2"],
        now=t0 + timedelta(minutes=1),
    )
    assert noop_at_cap is not None and noop_at_cap.added_user_ids == () and noop_at_cap.skipped_user_ids == ("u1", "u2")

    # Once temp_slot expires, active count drops to 999: adding 2 fails (999 + 2 > 1000), adding 1 succeeds
    with pytest.raises(PartyCapacityError) as bulk_exc:
        await add_party_members(
            db=db,
            party_id=party.id,
            server_id="111",
            user_ids=["u1", "new_1", "new_2"],
            now=t0 + timedelta(minutes=10),
        )
    assert bulk_exc.value.current_count == PARTY_MAX_MEMBERS - 1
    assert bulk_exc.value.requested_count == 2

    filled = await add_party_members(
        db=db,
        party_id=party.id,
        server_id="111",
        user_ids=["u1", "new_1"],
        now=t0 + timedelta(minutes=10),
    )
    assert filled is not None
    assert filled.added_user_ids == ("new_1",)
    assert filled.skipped_user_ids == ("u1",)
    assert len(filled.party.members) == PARTY_MAX_MEMBERS
