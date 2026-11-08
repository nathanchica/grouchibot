from dataclasses import dataclass
from datetime import UTC, datetime

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_FAME_TRANSACTIONS, COLLECTION_USER_FAME_TOTALS
from db.models import FameTransaction


@dataclass
class FameResult:
    success: bool
    new_total: int
    message: str
    already_famed_today: bool = False


@dataclass
class UserFameProfile:
    server_id: str
    user_id: str
    total_fame: int
    last_famed_at: datetime | None = None


async def get_user_fame(db: AsyncIOMotorDatabase, server_id: str, user_id: str) -> int:
    """Returns the total fame points for a user in a given server, or 0 if not found."""
    doc = await db[COLLECTION_USER_FAME_TOTALS].find_one({"server_id": str(server_id), "user_id": str(user_id)})
    if doc is None:
        return 0
    return int(doc.get("total_fame", 0))


async def get_user_fame_profile(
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


async def raise_user_fame(
    db: AsyncIOMotorDatabase,
    server_id: str,
    giver_id: str,
    receiver_id: str,
) -> FameResult:
    """Raises a target user's fame level by 1.

    Enforces the following rules:
    1. Users cannot give fame to themselves.
    2. Users can only give 1 standard fame transaction per target per calendar day (UTC),
       enforced atomically by the unique compound index on fame_transactions.
    3. If the target user has no prior fame data, their baseline is initialized to 0 and
       incremented to 1.
    """
    server_id_str = str(server_id)
    giver_id_str = str(giver_id)
    receiver_id_str = str(receiver_id)

    if giver_id_str == receiver_id_str:
        return FameResult(
            success=False,
            new_total=0,
            message="You cannot raise your own fame!",
        )

    now = datetime.now(UTC)
    tx = FameTransaction(
        server_id=server_id_str,
        giver_id=giver_id_str,
        receiver_id=receiver_id_str,
        amount=1,
        transaction_type="standard",
        timestamp=now,
    )

    # 1. Attempt to insert transaction record.
    # The unique compound index on (server_id, giver_id, receiver_id, date) with
    # partialFilterExpression { transaction_type: 'standard' } atomically prevents duplicate daily actions.
    try:
        await db[COLLECTION_FAME_TRANSACTIONS].insert_one(tx.to_dict())
    except DuplicateKeyError:
        return FameResult(
            success=False,
            new_total=0,
            message=f"You can't raise or drop a level of fame anymore for <@{receiver_id_str}> today!",
            already_famed_today=True,
        )

    # 2. Increment receiver's total fame atomically.
    # In MongoDB, if total_fame does not exist yet, $inc treats it as 0 and increments it to 1.
    result = await db[COLLECTION_USER_FAME_TOTALS].find_one_and_update(
        {
            "server_id": server_id_str,
            "user_id": receiver_id_str,
        },
        {
            "$inc": {"total_fame": 1},
            "$set": {"last_famed_at": now},
            "$setOnInsert": {
                "server_id": server_id_str,
                "user_id": receiver_id_str,
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )

    new_total = int(result["total_fame"]) if result and "total_fame" in result else 1
    return FameResult(
        success=True,
        new_total=new_total,
        message=f"Successfully raised <@{receiver_id_str}>'s fame to {new_total}!",
    )
