import copy
import re
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pymongo
from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_PARTIES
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
            elif op == "$ne":
                if _normalize_compare_value(doc_val) == _normalize_compare_value(target):
                    return False
            elif op == "$in":
                normalized_val = _normalize_compare_value(doc_val)
                normalized_targets = [_normalize_compare_value(item) for item in target]
                if isinstance(doc_val, list):
                    if not any(item in normalized_targets for item in normalized_val):
                        return False
                elif normalized_val not in normalized_targets:
                    return False
            else:
                raise AssertionError(f"Unsupported operator in fake collection: {op}")
        return True
    if isinstance(doc_val, list) and not isinstance(cond, list):
        normalized_target = _normalize_compare_value(cond)
        return any(_normalize_compare_value(item) == normalized_target for item in doc_val)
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
    member_subfields: list[str] = []
    for field in projection:
        if field == "_id":
            continue
        if field.startswith("members."):
            member_subfields.append(field.removeprefix("members."))
        elif field in copied:
            projected[field] = copied[field]
    if member_subfields:
        projected["members"] = [{sub: m.get(sub) for sub in member_subfields} for m in copied.get("members", [])]
    return projected


class InMemoryCursor:
    """Async cursor fake supporting sort, skip, and limit."""

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, key: str, direction: int = pymongo.ASCENDING) -> "InMemoryCursor":
        reverse = direction == pymongo.DESCENDING
        self._docs = sorted(self._docs, key=lambda d: d.get(key, ""), reverse=reverse)
        return self

    def skip(self, count: int) -> "InMemoryCursor":
        self._docs = self._docs[count:]
        return self

    def limit(self, count: int) -> "InMemoryCursor":
        self._docs = self._docs[:count]
        return self

    def __aiter__(self) -> "InMemoryCursor":
        self._iter = iter(self._docs)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._iter)
        except StopIteration as err:
            raise StopAsyncIteration from err


class InMemoryPartiesCollection:
    """In-memory fake Motor collection simulating MongoDB unique indexes, CAS updates, and $size/$slice."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []
        self.find_queries: list[dict[str, Any]] = []
        self.aggregate_pipelines: list[list[dict[str, Any]]] = []
        self.sessions_seen: list[Any] = []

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

    async def find_one(
        self,
        filt: dict[str, Any],
        projection: dict[str, Any] | None = None,
        *,
        session: Any = None,
    ) -> dict[str, Any] | None:
        if session is not None:
            self.sessions_seen.append(session)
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
        session: Any = None,
    ) -> dict[str, Any] | None:
        if session is not None:
            self.sessions_seen.append(session)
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

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None) -> InMemoryCursor:
        self.find_queries.append(copy.deepcopy(filt))
        matched = [_apply_projection(doc, projection) for doc in self.docs if _matches_filter(doc, filt)]
        return InMemoryCursor(matched)

    def aggregate(self, pipeline: list[dict[str, Any]]) -> InMemoryCursor:
        self.aggregate_pipelines.append(copy.deepcopy(pipeline))
        match_stage = pipeline[0]["$match"]
        project_stage = pipeline[1]["$project"]
        results: list[dict[str, Any]] = []
        for doc in self.docs:
            if not _matches_filter(doc, match_stage):
                continue
            members = doc.get("members", [])
            filter_cond = project_stage["has_expired"]["$gt"][0]["$size"]["$filter"]["cond"]["$and"]
            cutoff = _normalize_compare_value(filter_cond[1]["$lte"][1])
            has_expired = any(
                m.get("expires_at") is not None and _normalize_compare_value(m["expires_at"]) <= cutoff for m in members
            )
            projected_doc: dict[str, Any] = {
                "_id": doc["_id"],
                "server_id": doc["server_id"],
                "name": doc["name"],
                "alias": doc["alias"],
                "category": doc["category"],
                "access": doc["access"],
                "description": doc.get("description"),
                "role_id": doc.get("role_id"),
                "leader_ids": copy.deepcopy(doc.get("leader_ids", [])),
                "total_members": len(members),
                "has_expired": has_expired,
            }
            leader_members_proj = project_stage.get("leader_members")
            if isinstance(leader_members_proj, dict) and "$filter" in leader_members_proj:
                leader_set = set(doc.get("leader_ids", ()))
                projected_doc["leader_members"] = copy.deepcopy([m for m in members if m.get("user_id") in leader_set])
            members_proj = project_stage.get("members")
            if isinstance(members_proj, dict) and "$slice" in members_proj:
                slice_spec = members_proj["$slice"]
                slice_input, skip, limit = slice_spec[0], slice_spec[1], slice_spec[2]
                if slice_input == "$members":
                    ordered_members = members
                elif isinstance(slice_input, dict) and "$concatArrays" in slice_input:
                    leader_set = set(doc.get("leader_ids", ()))
                    branches = slice_input["$concatArrays"]
                    uses_join_sort = all(
                        isinstance(branch, dict)
                        and "$sortArray" in branch
                        and branch["$sortArray"].get("sortBy") == {"joined_at": 1, "user_id": 1}
                        for branch in branches
                    )
                    if uses_join_sort:
                        ordered_members = [
                            *sorted(
                                (m for m in members if m.get("user_id") in leader_set),
                                key=lambda m: (_normalize_compare_value(m["joined_at"]), m["user_id"]),
                            ),
                            *sorted(
                                (m for m in members if m.get("user_id") not in leader_set),
                                key=lambda m: (_normalize_compare_value(m["joined_at"]), m["user_id"]),
                            ),
                        ]
                    else:
                        ordered_members = [
                            *(m for m in members if m.get("user_id") in leader_set),
                            *(m for m in members if m.get("user_id") not in leader_set),
                        ]
                else:
                    raise AssertionError(f"Unsupported $slice input in fake collection: {slice_input!r}")
                projected_doc["members"] = copy.deepcopy(ordered_members[skip : skip + limit])
            results.append(projected_doc)
        return InMemoryCursor(results)


def attach_mock_party_transactions(mock_db: MagicMock, collection: InMemoryPartiesCollection) -> MagicMock:
    """Attaches an ACID-like transaction session mock with rollback to `mock_db.client`."""
    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    async def fake_with_transaction(coro: Any) -> Any:
        snapshot = copy.deepcopy(collection.docs)
        try:
            return await coro(mock_session)
        except BaseException:
            collection.docs = snapshot
            raise

    mock_session.with_transaction = AsyncMock(side_effect=fake_with_transaction)
    mock_db.client.start_session = AsyncMock(return_value=mock_session)
    return mock_session


def mock_parties_db(collection: Any) -> MagicMock:
    """Returns a mock Motor database routing `COLLECTION_PARTIES` to `collection`."""
    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: collection if name == COLLECTION_PARTIES else MagicMock()
    if isinstance(collection, InMemoryPartiesCollection):
        attach_mock_party_transactions(mock_db, collection)
    return mock_db
