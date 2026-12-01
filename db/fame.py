from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError

from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_USER_FAME_TOTALS,
    DEFAULT_FAME_CARD_TTL,
    FameCardAction,
    FameSource,
)
from db.models import (
    FameCard,
    FameTransaction,
    _coerce_optional_id_str,
    normalize_discord_id,
    normalize_discord_ids,
    validate_fame_card_id,
    validate_fame_source,
)


@dataclass
class FameResult:
    success: bool
    message: str
    new_totals: dict[str, int] = field(default_factory=dict)
    duplicate_source: bool = False


@dataclass
class UserFameProfile:
    server_id: str
    user_id: str
    total_fame: int
    last_famed_at: datetime | None = None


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


async def modify_users_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_ids: Iterable[str],
    amount: int = 1,
    source: FameSource | str | None = None,
    source_id: str | None = None,
) -> FameResult:
    """Atomically adjusts fame by `amount` (+1 or -1) for one or more unique target users.

    Enforces the following rules:
    1. `receiver_ids` must be non-empty; duplicates are collapsed while preserving order.
    2. Users cannot give fame to or drop fame for themselves.
    3. When `source_id` is provided, the unique partial index on
       `(server_id, source, source_id, giver_id, receiver_id)` prevents duplicate actions
       for that source instance and aborts the entire transaction on collision.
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
    source_id_str = _coerce_optional_id_str(source_id)

    action_word = "raise" if amount >= 0 else "drop"
    action_past = "raised" if amount >= 0 else "dropped"

    if giver_id_str in deduped_receivers:
        return FameResult(
            success=False,
            message=f"You cannot {action_word} your own fame!",
        )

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
        await db[COLLECTION_FAME_TRANSACTIONS].insert_many(tx_docs, ordered=True, session=session)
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

    try:
        async with await db.client.start_session() as session:
            totals_by_user = await session.with_transaction(_execute_modification)
    except DuplicateKeyError:
        if len(deduped_receivers) == 1:
            target_id = deduped_receivers[0]
            duplicate_msg = (
                f"You have already used this button to give fame to <@{target_id}>!"
                if resolved_source == FameSource.GIVE_FAME_BUTTON
                else f"You have already performed this fame action for <@{target_id}>!"
            )
        else:
            duplicate_msg = (
                "You have already used this button to give fame!"
                if resolved_source == FameSource.GIVE_FAME_BUTTON
                else "You have already performed this fame action!"
            )
        return FameResult(
            success=False,
            message=duplicate_msg,
            duplicate_source=True,
        )

    new_totals = {uid: totals_by_user.get(uid, amount) for uid in deduped_receivers}
    if len(deduped_receivers) == 1:
        target_id = deduped_receivers[0]
        message = f"Successfully {action_past} <@{target_id}>'s fame to {new_totals[target_id]}!"
    else:
        targets_summary = ", ".join(f"<@{uid}> ({new_totals[uid]})" for uid in deduped_receivers)
        message = f"Successfully {action_past} fame for {targets_summary}!"

    return FameResult(
        success=True,
        new_totals=new_totals,
        message=message,
    )


async def modify_user_fame(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_id: str,
    amount: int = 1,
    source: FameSource | str | None = None,
    source_id: str | None = None,
) -> FameResult:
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
) -> FameResult:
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
) -> FameResult:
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
) -> FameResult:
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

    return FameResult(
        success=True,
        new_totals={target_id_str: new_fame_val},
        message=f"Successfully set <@{target_id_str}>'s fame to {new_fame_val}!",
    )


async def create_fame_card(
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


async def get_fame_card(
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
