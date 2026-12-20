from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import DuplicateRecordError, is_unique_violation
from data.common.retry import run_transaction
from data.fame import executors
from data.fame.constants import (
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameMessage, FameMessageTarget, FameTransaction
from data.fame.types import FameMessageReactionResult
from data.fame.validators import (
    AdjustUsersFameInput,
    CreateFameMessageInput,
    RecordFameMessageReactionInput,
    SetUsersFameInput,
)
from utils.constants import MAX_BIGINT, MIN_BIGINT


def _checked_bigint_delta(*, new_total: int, previous_total: int) -> int:
    delta = new_total - previous_total
    if delta < MIN_BIGINT or delta > MAX_BIGINT:
        raise ValueError(f"fame delta {delta} exceeds signed 64-bit BIGINT bounds")
    return delta


async def handle_adjust_users_fame(
    *,
    server_id: int,
    giver_id: int,
    receiver_ids: Iterable[int],
    amount: int,
    sign: Literal[1, -1],
    source: FameSource,
    curr_time: datetime,
    source_id: int | str | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Validates inputs and atomically adjusts fame totals by `sign * amount` with audit logging."""
    # Validate via model_validate so BeforeValidators normalize iterables and source_id cleanly.
    params = AdjustUsersFameInput.model_validate(
        {
            "server_id": server_id,
            "giver_id": giver_id,
            "receiver_ids": receiver_ids,
            "amount": amount,
            "sign": sign,
            "source": source,
            "curr_time": curr_time,
            "source_id": source_id,
            "idempotency_key": idempotency_key,
        }
    )
    delta = params.delta
    resolved_key = params.resolved_idempotency_key

    async def _write(session: AsyncSession) -> dict[int, int]:
        transactions = [
            FameTransaction(
                server_id=params.server_id,
                giver_id=params.giver_id,
                receiver_id=receiver_id,
                amount=delta,
                transaction_type=FameTransactionType.STANDARD,
                source=params.source,
                source_id=params.source_id,
                idempotency_key=resolved_key,
                timestamp=params.curr_time,
            )
            for receiver_id in params.receiver_ids
        ]
        try:
            await executors.insert_fame_transactions(session=session, transactions=transactions)
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError("Duplicate fame transaction record") from err
            raise
        return await executors.increment_user_fame_totals(
            session=session,
            server_id=params.server_id,
            user_ids=params.receiver_ids,
            delta=delta,
            curr_time=params.curr_time,
        )

    totals_by_user = await run_transaction(_write)

    return {uid: totals_by_user.get(uid, delta) for uid in params.receiver_ids}


async def handle_set_users_fame(
    *,
    server_id: int,
    giver_id: int,
    fame_by_user_id: Mapping[int, int],
    source: FameSource,
    curr_time: datetime,
    transaction_type: FameTransactionType = FameTransactionType.ADMIN_OVERRIDE,
    source_id: int | str | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Validates target fame totals, overwrites running totals, and records exact delta transactions."""
    # Validate through model_validate so non-mapping runtime inputs raise ValidationError rather than TypeError.
    params = SetUsersFameInput.model_validate(
        {
            "server_id": server_id,
            "giver_id": giver_id,
            "fame_by_user_id": fame_by_user_id,
            "source": source,
            "curr_time": curr_time,
            "transaction_type": transaction_type,
            "source_id": source_id,
            "idempotency_key": idempotency_key,
        }
    )
    resolved_key = params.resolved_idempotency_key

    async def _write(session: AsyncSession) -> None:
        previous_totals = await executors.overwrite_user_fame_totals(
            session=session,
            server_id=params.server_id,
            fame_by_user_id=params.fame_by_user_id,
            curr_time=params.curr_time,
        )
        transactions = [
            FameTransaction(
                server_id=params.server_id,
                giver_id=params.giver_id,
                receiver_id=uid,
                amount=_checked_bigint_delta(
                    new_total=new_total,
                    previous_total=previous_totals.get(uid, 0),
                ),
                transaction_type=params.transaction_type,
                source=params.source,
                source_id=params.source_id,
                idempotency_key=resolved_key,
                timestamp=params.curr_time,
            )
            for uid, new_total in params.fame_by_user_id.items()
        ]
        try:
            await executors.insert_fame_transactions(session=session, transactions=transactions)
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError("Duplicate fame transaction record") from err
            raise

    await run_transaction(_write)

    return dict(params.fame_by_user_id)


async def handle_create_fame_message(
    *,
    message_id: int,
    server_id: int,
    channel_id: int,
    actor_id: int,
    target_ids: Iterable[int],
    reaction_emoji: str | int,
    emoji_display: str,
    curr_time: datetime,
    reply_message_id: int | None = None,
) -> FameMessage:
    """Validates tracked fame message metadata and targets, then persists `FameMessage` transactionally."""
    params = CreateFameMessageInput.model_validate(
        {
            "message_id": message_id,
            "server_id": server_id,
            "channel_id": channel_id,
            "actor_id": actor_id,
            "target_ids": target_ids,
            "reaction_emoji": reaction_emoji,
            "emoji_display": emoji_display,
            "curr_time": curr_time,
            "reply_message_id": reply_message_id,
        }
    )

    async def _write(session: AsyncSession) -> FameMessage:
        fame_message = FameMessage(
            message_id=params.message_id,
            server_id=params.server_id,
            channel_id=params.channel_id,
            actor_id=params.actor_id,
            reply_message_id=params.reply_message_id,
            reaction_emoji=params.reaction_emoji,
            emoji_display=params.emoji_display,
            join_count=0,
            created_at=params.curr_time,
            targets=[FameMessageTarget(message_id=params.message_id, target_id=uid) for uid in params.target_ids],
        )
        try:
            return await executors.insert_fame_message(session=session, fame_message=fame_message)
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError(f"Fame message '{params.message_id}' already exists") from err
            raise

    return await run_transaction(_write)


async def handle_record_fame_message_reaction(
    *,
    message_id: int,
    server_id: int,
    giver_id: int,
    curr_time: datetime,
) -> FameMessageReactionResult | None:
    """Atomically awards +1 reaction fame and increments `join_count` for a tracked fame message."""
    params = RecordFameMessageReactionInput(
        message_id=message_id,
        server_id=server_id,
        giver_id=giver_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> FameMessageReactionResult | None:
        post = await executors.select_fame_message(session=session, message_id=params.message_id)
        if post is None or post.server_id != params.server_id:
            return None

        display_target_ids = tuple(post.display_target_ids)
        eligible_target_ids = (
            () if params.giver_id == post.actor_id else tuple(tid for tid in post.target_ids if tid != params.giver_id)
        )
        if not eligible_target_ids:
            return FameMessageReactionResult(
                applied=False,
                message_id=post.message_id,
                reply_message_id=post.reply_message_id,
                server_id=post.server_id,
                channel_id=post.channel_id,
                actor_id=post.actor_id,
                display_target_ids=display_target_ids,
                receiver_ids=(),
                emoji_display=post.emoji_display,
                join_count=post.join_count,
            )

        transactions = [
            FameTransaction(
                server_id=post.server_id,
                giver_id=params.giver_id,
                receiver_id=receiver_id,
                amount=1,
                transaction_type=FameTransactionType.STANDARD,
                source=FameSource.FAME_REPLY_REACTION,
                source_id=str(post.message_id),
                idempotency_key=None,
                timestamp=params.curr_time,
            )
            for receiver_id in eligible_target_ids
        ]
        try:
            await executors.insert_fame_transactions(session=session, transactions=transactions)
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError("Duplicate fame reply reaction") from err
            raise

        await executors.increment_user_fame_totals(
            session=session,
            server_id=post.server_id,
            user_ids=eligible_target_ids,
            delta=1,
            curr_time=params.curr_time,
        )
        new_join_count = await executors.increment_fame_message_join_count(
            session=session,
            message_id=post.message_id,
            delta=1,
        )
        return FameMessageReactionResult(
            applied=True,
            message_id=post.message_id,
            reply_message_id=post.reply_message_id,
            server_id=post.server_id,
            channel_id=post.channel_id,
            actor_id=post.actor_id,
            display_target_ids=display_target_ids,
            receiver_ids=eligible_target_ids,
            emoji_display=post.emoji_display,
            join_count=new_join_count,
        )

    return await run_transaction(_write)
