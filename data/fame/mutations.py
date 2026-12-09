from collections.abc import Iterable, Mapping
from datetime import datetime

from data.common.types import SnowflakeInput
from data.fame.constants import (
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameMessage
from data.fame.mutation_handlers import (
    handle_adjust_users_fame,
    handle_create_fame_message,
    handle_record_fame_message_reaction,
    handle_set_users_fame,
)
from data.fame.types import FameMessageReactionResult


async def increment_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    receiver_ids: Iterable[SnowflakeInput],
    source: FameSource | str,
    curr_time: datetime,
    amount: int = 1,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Atomically increments fame totals for one or more users and logs audit transactions.

    Args:
        server_id: Server Discord snowflake ID.
        giver_id: Actor Discord snowflake ID (cannot appear in `receiver_ids`).
        receiver_ids: Non-empty iterable of target user IDs (deduplicated preserving order).
        source: Trigger source for the fame transactions.
        curr_time: Current UTC timestamp written to transaction `timestamp` and `last_famed_at`.
        amount: Positive integer amount to add to each receiver's `total_fame`.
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
        curr_time=curr_time,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def decrement_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    receiver_ids: Iterable[SnowflakeInput],
    source: FameSource | str,
    curr_time: datetime,
    amount: int = 1,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Atomically decrements fame totals for one or more users and logs audit transactions.

    Args:
        server_id: Server Discord snowflake ID.
        giver_id: Actor Discord snowflake ID (cannot appear in `receiver_ids`).
        receiver_ids: Non-empty iterable of target user IDs (deduplicated preserving order).
        source: Trigger source for the fame transactions.
        curr_time: Current UTC timestamp written to transaction `timestamp` and `last_famed_at`.
        amount: Positive integer amount to subtract from each receiver's `total_fame`.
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
        curr_time=curr_time,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def set_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    fame_by_user_id: Mapping[SnowflakeInput, int],
    source: FameSource | str,
    curr_time: datetime,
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
        curr_time: Current UTC timestamp written to transaction `timestamp` and `last_famed_at`.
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
        curr_time=curr_time,
        transaction_type=transaction_type,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )


async def create_fame_message(
    *,
    message_id: SnowflakeInput,
    server_id: SnowflakeInput,
    channel_id: SnowflakeInput,
    actor_id: SnowflakeInput,
    target_ids: Iterable[SnowflakeInput],
    reaction_emoji: SnowflakeInput,
    emoji_display: str,
    curr_time: datetime,
    reply_message_id: SnowflakeInput | None = None,
) -> FameMessage:
    """Persists a tracked fame message for reaction join-in tracking across restarts.

    Args:
        message_id: Discord message snowflake ID of the author's command message.
        server_id: Server Discord snowflake ID.
        channel_id: Channel Discord snowflake ID containing the message.
        actor_id: Discord snowflake ID of the user who ran the fame command.
        target_ids: Non-empty iterable of tracked target user IDs (deduplicated preserving order).
        reaction_emoji: Normalized configured emoji (Unicode emoji or custom emoji ID).
        emoji_display: Rendered emoji string used in the reply text (e.g. `👍` or `<:name:id>`).
        curr_time: Current UTC timestamp written to `created_at`.
        reply_message_id: Optional Discord message snowflake ID of the bot's live-counter reply.

    Returns:
        The persisted `FameMessage` with its ordered `targets` relationship loaded.
    """
    return await handle_create_fame_message(
        message_id=message_id,
        server_id=server_id,
        channel_id=channel_id,
        actor_id=actor_id,
        target_ids=target_ids,
        reaction_emoji=reaction_emoji,
        emoji_display=emoji_display,
        curr_time=curr_time,
        reply_message_id=reply_message_id,
    )


async def record_fame_message_reaction(
    *,
    message_id: SnowflakeInput,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    curr_time: datetime,
) -> FameMessageReactionResult | None:
    """Atomically applies +1 fame from a join-in reaction and increments `join_count`.

    Args:
        message_id: Discord message snowflake ID of the tracked fame command message.
        server_id: Server Discord snowflake ID.
        giver_id: Discord snowflake ID of the reacting user.
        curr_time: Current UTC timestamp written to audit transactions and `last_famed_at`.

    Returns:
        A `FameMessageReactionResult` when `message_id` exists for `server_id`, or `None` if
        missing or belonging to another server.
    """
    return await handle_record_fame_message_reaction(
        message_id=message_id,
        server_id=server_id,
        giver_id=giver_id,
        curr_time=curr_time,
    )
