from collections.abc import Iterable, Mapping
from datetime import timedelta

from data.common.types import SnowflakeInput, UUIDInput
from data.fame.constants import (
    DEFAULT_FAME_CARD_TTL,
    FameCardAction,
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameCard
from data.fame.mutation_handlers import (
    handle_adjust_users_fame,
    handle_create_fame_card,
    handle_delete_expired_fame_cards,
    handle_set_users_fame,
)


async def increment_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    receiver_ids: Iterable[SnowflakeInput],
    amount: int = 1,
    source: FameSource | str,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Atomically increments fame totals for one or more users and logs audit transactions.

    Args:
        server_id: Server Discord snowflake ID.
        giver_id: Actor Discord snowflake ID (cannot appear in `receiver_ids`).
        receiver_ids: Non-empty iterable of target user IDs (deduplicated preserving order).
        amount: Positive integer amount to add to each receiver's `total_fame`.
        source: Trigger source for the fame transactions.
        source_id: Optional source entity ID (such as a Discord message ID) for uniqueness checks.
        idempotency_key: Optional per-server idempotency key preventing duplicate writes.

    Returns:
        Ordered mapping of `{user_id: new_total_fame}` for each unique receiver.
    """
    return await handle_adjust_users_fame(
        server_id=server_id,
        giver_id=giver_id,
        receiver_ids=receiver_ids,
        amount=amount,
        sign=1,
        source=source,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def decrement_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    receiver_ids: Iterable[SnowflakeInput],
    amount: int = 1,
    source: FameSource | str,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Atomically decrements fame totals for one or more users and logs audit transactions.

    Args:
        server_id: Server Discord snowflake ID.
        giver_id: Actor Discord snowflake ID (cannot appear in `receiver_ids`).
        receiver_ids: Non-empty iterable of target user IDs (deduplicated preserving order).
        amount: Positive integer amount to subtract from each receiver's `total_fame`.
        source: Trigger source for the fame transactions.
        source_id: Optional source entity ID (such as a Discord message ID) for uniqueness checks.
        idempotency_key: Optional per-server idempotency key preventing duplicate writes.

    Returns:
        Ordered mapping of `{user_id: new_total_fame}` for each unique receiver.
    """
    return await handle_adjust_users_fame(
        server_id=server_id,
        giver_id=giver_id,
        receiver_ids=receiver_ids,
        amount=amount,
        sign=-1,
        source=source,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def set_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    fame_by_user_id: Mapping[SnowflakeInput, int],
    source: FameSource | str,
    transaction_type: FameTransactionType | str = FameTransactionType.ADMIN_OVERRIDE,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Atomically overwrites target users' fame totals and records audit delta transactions.

    Args:
        server_id: Server Discord snowflake ID.
        giver_id: Actor Discord snowflake ID recorded on each audit transaction.
        fame_by_user_id: Non-empty mapping of `{target_user_id: target_total_fame}` to set.
        source: Trigger source for the audit transactions.
        transaction_type: Transaction classification stored on the audit rows (defaults to
            `FameTransactionType.ADMIN_OVERRIDE`).
        source_id: Optional source entity ID for per-source uniqueness checks.
        idempotency_key: Optional per-server idempotency key preventing duplicate writes.

    Returns:
        Ordered mapping of `{user_id: new_total_fame}` for each updated target user.
    """
    return await handle_set_users_fame(
        server_id=server_id,
        giver_id=giver_id,
        fame_by_user_id=fame_by_user_id,
        source=source,
        transaction_type=transaction_type,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def create_fame_card(
    *,
    server_id: SnowflakeInput,
    actor_id: SnowflakeInput,
    target_ids: Iterable[SnowflakeInput],
    action: FameCardAction | str = FameCardAction.RAISE,
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
    card_id: UUIDInput | None = None,
) -> FameCard:
    """Persists a fame action card record for interactive button state across restarts.

    Args:
        server_id: Server Discord snowflake ID.
        actor_id: Discord snowflake ID of the user who triggered the card.
        target_ids: Non-empty iterable of target user IDs (deduplicated preserving order).
        action: Interactive action type stored on the card.
        ttl: Positive lifetime from creation until the card expires.
        card_id: Optional explicit UUID for the card (generated automatically if `None`).

    Returns:
        The persisted `FameCard` with its ordered `targets` relationship loaded.
    """
    return await handle_create_fame_card(
        server_id=server_id,
        actor_id=actor_id,
        target_ids=target_ids,
        action=action,
        ttl=ttl,
        card_id=card_id,
    )


async def delete_expired_fame_cards() -> int:
    """Deletes expired fame cards and cascades to their target rows.

    Returns:
        Number of expired `FameCard` rows deleted (with `fame_card_targets` cascaded).
    """
    return await handle_delete_expired_fame_cards()
