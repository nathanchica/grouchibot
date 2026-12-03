import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pymongo
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument, UpdateOne
from pymongo.errors import BulkWriteError, DuplicateKeyError

from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_USER_FAME_TOTALS,
    DEFAULT_FAME_CARD_TTL,
    MENTION_COMMAND_FAME_SOURCES,
    FameCardAction,
    FameSource,
)
from db.errors import DuplicateRecordError, is_duplicate_key_error
from db.models import FameCard, FameTransaction
from db.validators import (
    ensure_utc_datetime,
    normalize_discord_id,
    normalize_discord_ids,
    normalize_optional_discord_id,
    validate_fame_card_id,
    validate_fame_source,
)

DEFAULT_FAME_BOARD_LOOKBACK: Final[timedelta] = timedelta(days=7)


@dataclass
class UserFameProfile:
    server_id: str
    user_id: str
    total_fame: int
    last_famed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FameBoardEntry:
    user_id: str
    total_fame: int
    delta_7d: int = 0


@dataclass(frozen=True, slots=True)
class FameBoardPage:
    entries: tuple[FameBoardEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


async def get_server_fame_total_count(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
) -> int:
    """Returns the number of users with tracked fame records in `server_id`."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    return int(await db[COLLECTION_USER_FAME_TOTALS].count_documents({"server_id": server_id_str}))


async def _load_fame_page_totals(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    skip: int,
    limit: int,
) -> list[tuple[str, int]]:
    """Loads one descending page of `(user_id, total_fame)` rows from `user_fame_totals`."""
    totals_cursor = (
        db[COLLECTION_USER_FAME_TOTALS]
        .find(
            {"server_id": server_id},
            projection={"user_id": 1, "total_fame": 1},
        )
        .sort([("total_fame", pymongo.DESCENDING), ("user_id", pymongo.ASCENDING)])
        .skip(skip)
        .limit(limit)
    )
    totals_rows: list[tuple[str, int]] = []
    async for doc in totals_cursor:
        user_id = doc.get("user_id")
        if user_id is None:
            continue
        totals_rows.append((str(user_id), int(doc.get("total_fame", 0))))
    return totals_rows


async def _load_fame_deltas_for_users(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_ids: Sequence[str],
    cutoff: datetime,
) -> dict[str, int]:
    """Aggregates net fame transaction deltas since `cutoff` for `user_ids`."""
    pipeline = [
        {
            "$match": {
                "server_id": server_id,
                "receiver_id": {"$in": list(user_ids)},
                "timestamp": {"$gte": cutoff},
            }
        },
        {
            "$group": {
                "_id": "$receiver_id",
                "delta": {"$sum": "$amount"},
            }
        },
    ]
    deltas_cursor = db[COLLECTION_FAME_TRANSACTIONS].aggregate(pipeline)
    deltas_by_user: dict[str, int] = {}
    async for doc in deltas_cursor:
        receiver_id = doc.get("_id")
        if receiver_id is None:
            continue
        deltas_by_user[str(receiver_id)] = int(doc.get("delta", 0))
    return deltas_by_user


async def get_server_fame_board_page(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    page: int = 0,
    page_size: int = 25,
    lookback: timedelta = DEFAULT_FAME_BOARD_LOOKBACK,
    now: datetime | None = None,
) -> FameBoardPage:
    """Loads one page of server fame rankings descending and aggregates 7-day deltas for that page."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if lookback <= timedelta(0):
        raise ValueError("lookback must be positive")
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    resolved_now = datetime.now(UTC) if now is None else ensure_utc_datetime(now)
    cutoff = resolved_now - lookback

    total_count = await get_server_fame_total_count(db=db, server_id=server_id_str)
    if total_count <= 0:
        return FameBoardPage(
            entries=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
        )

    total_pages = math.ceil(total_count / page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    totals_rows = await _load_fame_page_totals(
        db=db,
        server_id=server_id_str,
        skip=clamped_page * page_size,
        limit=page_size,
    )
    if not totals_rows:
        return FameBoardPage(
            entries=(),
            page=clamped_page,
            page_size=page_size,
            total_count=total_count,
            total_pages=total_pages,
        )

    deltas_by_user = await _load_fame_deltas_for_users(
        db=db,
        server_id=server_id_str,
        user_ids=[user_id for user_id, _ in totals_rows],
        cutoff=cutoff,
    )
    entries = tuple(
        sorted(
            (
                FameBoardEntry(
                    user_id=user_id,
                    total_fame=total_fame,
                    delta_7d=deltas_by_user.get(user_id, 0),
                )
                for user_id, total_fame in totals_rows
            ),
            key=lambda entry: (-entry.total_fame, entry.user_id),
        )
    )
    return FameBoardPage(
        entries=entries,
        page=clamped_page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


async def get_user_fame_profile(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    user_id: str,
) -> UserFameProfile:
    """Returns the fame profile of a user without modifying the database.

    If the user has no record in user_fame_totals, returns a profile with total_fame = 0
    and last_famed_at = None.
    """
    doc = await db[COLLECTION_USER_FAME_TOTALS].find_one({"server_id": str(server_id), "user_id": str(user_id)})
    if doc is None:
        return UserFameProfile(
            server_id=str(server_id),
            user_id=str(user_id),
            total_fame=0,
            last_famed_at=None,
        )
    return UserFameProfile(
        server_id=str(server_id),
        user_id=str(user_id),
        total_fame=int(doc.get("total_fame", 0)),
        last_famed_at=doc.get("last_famed_at"),
    )


def build_mention_idempotency_key(*, message_id: str) -> str:
    """Returns the action-independent idempotency key shared by mention commands for a message."""
    normalized_message_id = normalize_discord_id(message_id, field_name="message_id")
    return f"mention_command:{normalized_message_id}"


async def has_mention_command_executed(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    message_id: str,
) -> bool:
    """Returns True when any mention fame/defame transaction already succeeded for `(server_id, message_id)`."""
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    idempotency_key = build_mention_idempotency_key(message_id=message_id)
    doc = await db[COLLECTION_FAME_TRANSACTIONS].find_one(
        {
            "server_id": server_id_str,
            "idempotency_key": idempotency_key,
        },
        projection={"_id": 1},
    )
    return doc is not None


async def modify_users_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_ids: Iterable[str],
    amount: int = 1,
    source: FameSource | str | None = None,
    source_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, int]:
    """Atomically adjusts fame by `amount` (+1 or -1) for one or more unique target users.

    Returns an ordered mapping of `{receiver_id: new_total_fame}`.
    Enforces the following rules:
    1. `receiver_ids` must be non-empty; duplicates are collapsed while preserving order.
    2. Raises `ValueError` when `giver_id` is included in `receiver_ids`.
    3. When `source_id` is provided, the unique partial index on
       `(server_id, source, source_id, giver_id, receiver_id)` prevents duplicate actions
       for that source instance, and mention commands also share an action-independent
       `idempotency_key` (`mention_command:<source_id>`) indexed on
       `(server_id, idempotency_key, giver_id, receiver_id)` so raise/defame edits collide
       and raise `DuplicateRecordError`.
    4. Targets without prior fame records are initialized from 0 and adjusted by `amount`.
    """
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    giver_id_str = normalize_discord_id(giver_id, field_name="giver_id")
    deduped_receivers = normalize_discord_ids(receiver_ids, field_name="receiver_id", param_name="receiver_ids")
    if not deduped_receivers:
        raise ValueError("receiver_ids must contain at least one target user ID")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise ValueError("amount must be an integer")

    resolved_source = (
        validate_fame_source(source)
        if source is not None
        else (FameSource.FAME_RAISE_COMMAND if amount >= 0 else FameSource.FAME_DROP_COMMAND)
    )
    source_id_str = normalize_optional_discord_id(source_id, field_name="source_id")
    resolved_idempotency_key = normalize_optional_discord_id(idempotency_key, field_name="idempotency_key")
    if (
        resolved_idempotency_key is None
        and source_id_str is not None
        and resolved_source in MENTION_COMMAND_FAME_SOURCES
    ):
        resolved_idempotency_key = build_mention_idempotency_key(message_id=source_id_str)

    if giver_id_str in deduped_receivers:
        raise ValueError("giver_id cannot be included in receiver_ids")

    now = datetime.now(UTC)
    tx_docs = [
        FameTransaction(
            server_id=server_id_str,
            giver_id=giver_id_str,
            receiver_id=receiver_id_str,
            amount=amount,
            transaction_type="standard",
            source=resolved_source,
            source_id=source_id_str,
            idempotency_key=resolved_idempotency_key,
            timestamp=now,
        ).to_dict(include_id=False)
        for receiver_id_str in deduped_receivers
    ]
    bulk_ops = [
        UpdateOne(
            {
                "server_id": server_id_str,
                "user_id": receiver_id_str,
            },
            {
                "$inc": {"total_fame": amount},
                "$set": {"last_famed_at": now},
                "$setOnInsert": {
                    "server_id": server_id_str,
                    "user_id": receiver_id_str,
                },
            },
            upsert=True,
        )
        for receiver_id_str in deduped_receivers
    ]

    # Execute transaction records, total adjustments, and post-update read inside one ACID transaction
    async def _execute_modification(session) -> dict[str, int]:
        try:
            await db[COLLECTION_FAME_TRANSACTIONS].insert_many(tx_docs, ordered=True, session=session)
        except (DuplicateKeyError, BulkWriteError) as err:
            # Propagate DuplicateRecordError out of callback so with_transaction aborts cleanly
            if is_duplicate_key_error(exc=err):
                raise DuplicateRecordError("Duplicate fame transaction record") from err
            raise
        await db[COLLECTION_USER_FAME_TOTALS].bulk_write(bulk_ops, ordered=True, session=session)
        cursor = db[COLLECTION_USER_FAME_TOTALS].find(
            {
                "server_id": server_id_str,
                "user_id": {"$in": deduped_receivers},
            },
            projection={"user_id": 1, "total_fame": 1},
            session=session,
        )
        totals_by_user: dict[str, int] = {}
        async for doc in cursor:
            totals_by_user[str(doc["user_id"])] = int(doc.get("total_fame", 0))
        return totals_by_user

    async with await db.client.start_session() as session:
        totals_by_user = await session.with_transaction(_execute_modification)

    return {uid: totals_by_user.get(uid, amount) for uid in deduped_receivers}


async def modify_user_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_id: str,
    amount: int = 1,
    source: FameSource | str | None = None,
    source_id: str | None = None,
) -> dict[str, int]:
    """Adjusts a single target user's fame level by amount (+1 or -1)."""
    receiver_id_str = normalize_discord_id(receiver_id, field_name="receiver_id")
    return await modify_users_fame(
        db=db,
        server_id=server_id,
        giver_id=giver_id,
        receiver_ids=[receiver_id_str],
        amount=amount,
        source=source,
        source_id=source_id,
    )


async def raise_user_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_id: str,
    source: FameSource | str | None = None,
    source_id: str | None = None,
) -> dict[str, int]:
    """Raises a target user's fame level by 1."""
    return await modify_user_fame(
        db=db,
        server_id=server_id,
        giver_id=giver_id,
        receiver_id=receiver_id,
        amount=1,
        source=FameSource.FAME_RAISE_COMMAND if source is None else source,
        source_id=source_id,
    )


async def drop_user_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_id: str,
    source: FameSource | str | None = None,
    source_id: str | None = None,
) -> dict[str, int]:
    """Decreases a target user's fame level by 1."""
    return await modify_user_fame(
        db=db,
        server_id=server_id,
        giver_id=giver_id,
        receiver_id=receiver_id,
        amount=-1,
        source=FameSource.FAME_DROP_COMMAND if source is None else source,
        source_id=source_id,
    )


async def set_user_fame_as_admin(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    setter_id: str,
    target_id: str,
    new_fame: int,
) -> dict[str, int]:
    """Overwrites a target user's fame level to a specified value (admin override)."""
    server_id_str = str(server_id)
    setter_id_str = str(setter_id)
    target_id_str = str(target_id)
    new_fame_val = int(new_fame)
    now = datetime.now(UTC)

    # Execute total overwrite and override audit transaction inside a multi-document ACID transaction
    async def _execute_admin_set(session):
        # 1. Overwrite receiver's total fame atomically and retrieve pre-update document
        old_doc = await db[COLLECTION_USER_FAME_TOTALS].find_one_and_update(
            {
                "server_id": server_id_str,
                "user_id": target_id_str,
            },
            {
                "$set": {
                    "total_fame": new_fame_val,
                    "last_famed_at": now,
                },
                "$setOnInsert": {
                    "server_id": server_id_str,
                    "user_id": target_id_str,
                },
            },
            upsert=True,
            return_document=ReturnDocument.BEFORE,
            session=session,
        )

        old_fame = int(old_doc.get("total_fame", 0)) if old_doc else 0
        delta = new_fame_val - old_fame

        # 2. Record the override transaction with the exact delta
        tx = FameTransaction(
            server_id=server_id_str,
            giver_id=setter_id_str,
            receiver_id=target_id_str,
            amount=delta,
            transaction_type="admin_override",
            source=FameSource.FAME_SET_COMMAND,
            source_id=None,
            timestamp=now,
        )
        await db[COLLECTION_FAME_TRANSACTIONS].insert_one(tx.to_dict(), session=session)

    async with await db.client.start_session() as session:
        await session.with_transaction(_execute_admin_set)

    return {target_id_str: new_fame_val}


async def create_fame_card_record(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    actor_id: str,
    target_ids: Iterable[str],
    action: FameCardAction = "raise",
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
    card_id: str | None = None,
) -> FameCard:
    """Persists a fame action card record for button state across bot restarts."""
    if ttl <= timedelta(0):
        raise ValueError("ttl must be positive")
    now = datetime.now(UTC)
    card_kwargs: dict[str, Any] = {
        "server_id": server_id,
        "actor_id": actor_id,
        "target_ids": target_ids,
        "action": action,
        "created_at": now,
        "expires_at": now + ttl,
    }
    if card_id is not None:
        card_kwargs["card_id"] = card_id
    card = FameCard(**card_kwargs)
    await db[COLLECTION_FAME_CARDS].insert_one(card.to_dict(include_id=False))
    return card


async def get_fame_card_record(
    *,
    db: AsyncIOMotorDatabase,
    card_id: str,
) -> FameCard | None:
    """Returns an unexpired FameCard by `card_id`, or None if missing or expired."""
    normalized_card_id = validate_fame_card_id(card_id)
    now = datetime.now(UTC)
    doc = await db[COLLECTION_FAME_CARDS].find_one(
        {
            "card_id": normalized_card_id,
            "expires_at": {"$gt": now},
        }
    )
    if doc is None:
        return None
    card = FameCard.from_dict(doc)
    return card if card.expires_at > now else None
