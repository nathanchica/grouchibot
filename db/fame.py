from dataclasses import dataclass
from datetime import UTC, datetime

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_FAME_TRANSACTIONS, COLLECTION_USER_FAME_TOTALS, FameSource
from db.models import FameTransaction, _coerce_optional_id_str, validate_fame_source


@dataclass
class FameResult:
    success: bool
    new_total: int
    message: str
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
    """Adjusts a target user's fame level by amount (+1 or -1).

    Enforces the following rules:
    1. Users cannot give fame to or drop fame for themselves.
    2. When `source_id` is provided, the unique partial index on
       `(server_id, source, source_id, giver_id)` prevents duplicate actions for that source instance.
    3. If the target user has no prior fame data, their baseline is initialized to 0 and
       incremented/decremented by amount.
    """
    server_id_str = str(server_id)
    giver_id_str = str(giver_id)
    receiver_id_str = str(receiver_id)
    resolved_source = (
        validate_fame_source(source)
        if source is not None
        else (FameSource.FAME_RAISE_COMMAND if amount >= 0 else FameSource.FAME_DROP_COMMAND)
    )
    source_id_str = _coerce_optional_id_str(source_id)

    action_word = "raise" if amount >= 0 else "drop"
    action_past = "raised" if amount >= 0 else "dropped"

    if giver_id_str == receiver_id_str:
        return FameResult(
            success=False,
            new_total=0,
            message=f"You cannot {action_word} your own fame!",
        )

    now = datetime.now(UTC)
    tx = FameTransaction(
        server_id=server_id_str,
        giver_id=giver_id_str,
        receiver_id=receiver_id_str,
        amount=amount,
        transaction_type="standard",
        source=resolved_source,
        source_id=source_id_str,
        timestamp=now,
    )

    # Execute transaction record and total adjustment inside a multi-document ACID transaction
    async def _execute_modification(session):
        # 1. Insert transaction record. When source_id is set, the unique partial index on
        # (server_id, source, source_id, giver_id) atomically prevents duplicate actions per source instance.
        await db[COLLECTION_FAME_TRANSACTIONS].insert_one(tx.to_dict(), session=session)

        # 2. Adjust receiver's total fame atomically.
        return await db[COLLECTION_USER_FAME_TOTALS].find_one_and_update(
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
            return_document=ReturnDocument.AFTER,
            session=session,
        )

    try:
        async with await db.client.start_session() as session:
            result = await session.with_transaction(_execute_modification)
    except DuplicateKeyError:
        duplicate_msg = (
            f"You have already used this button to give fame to <@{receiver_id_str}>!"
            if resolved_source == FameSource.GIVE_FAME_BUTTON
            else f"You have already performed this fame action for <@{receiver_id_str}>!"
        )
        return FameResult(
            success=False,
            new_total=0,
            message=duplicate_msg,
            duplicate_source=True,
        )

    new_total = int(result["total_fame"]) if result and "total_fame" in result else amount
    return FameResult(
        success=True,
        new_total=new_total,
        message=f"Successfully {action_past} <@{receiver_id_str}>'s fame to {new_total}!",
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
        new_total=new_fame_val,
        message=f"Successfully set <@{target_id_str}>'s fame to {new_fame_val}!",
    )
