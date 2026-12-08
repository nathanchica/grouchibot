from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import DuplicateRecordError, is_unique_violation
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import MAX_BIGINT, MIN_BIGINT, CurrTimeInput
from data.fame import executors
from data.fame.constants import (
    DEFAULT_FAME_CARD_TTL,
    FameCardAction,
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameCard, FameCardTarget, FameTransaction
from data.fame.validators import (
    AdjustUsersFameInput,
    CreateFameCardInput,
    SetUsersFameInput,
)


def _checked_bigint_delta(*, new_total: int, previous_total: int) -> int:
    delta = new_total - previous_total
    if delta < MIN_BIGINT or delta > MAX_BIGINT:
        raise ValueError(f"fame delta {delta} exceeds signed 64-bit BIGINT bounds")
    return delta


async def handle_adjust_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    receiver_ids: Iterable[SnowflakeInput],
    amount: int,
    sign: Literal[1, -1],
    source: FameSource | str,
    curr_time: datetime,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Validates inputs and atomically adjusts fame totals by `sign * amount` with audit logging."""
    params = AdjustUsersFameInput(
        server_id=server_id,
        giver_id=giver_id,
        receiver_ids=receiver_ids,
        amount=amount,
        sign=sign,
        source=source,
        curr_time=curr_time,
        source_id=source_id,
        idempotency_key=idempotency_key,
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
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    fame_by_user_id: Mapping[SnowflakeInput, int],
    source: FameSource | str,
    curr_time: datetime,
    transaction_type: FameTransactionType | str = FameTransactionType.ADMIN_OVERRIDE,
    source_id: SnowflakeInput | None = None,
    idempotency_key: str | None = None,
) -> dict[int, int]:
    """Validates target fame totals, overwrites running totals, and records exact delta transactions."""
    params = SetUsersFameInput(
        server_id=server_id,
        giver_id=giver_id,
        fame_by_user_id=fame_by_user_id,
        source=source,
        curr_time=curr_time,
        transaction_type=transaction_type,
        source_id=source_id,
        idempotency_key=idempotency_key,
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


async def handle_create_fame_card(
    *,
    server_id: SnowflakeInput,
    actor_id: SnowflakeInput,
    target_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
    action: FameCardAction | str = FameCardAction.RAISE,
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
    card_id: UUIDInput | None = None,
) -> FameCard:
    """Validates fame card metadata and targets, then persists the `FameCard` transactionally."""
    params = CreateFameCardInput(
        server_id=server_id,
        actor_id=actor_id,
        target_ids=target_ids,
        curr_time=curr_time,
        action=action,
        ttl=ttl,
        card_id=card_id,
    )
    resolved_card_id = uuid4() if params.card_id is None else params.card_id

    async def _write(session: AsyncSession) -> FameCard:
        card = FameCard(
            card_id=resolved_card_id,
            server_id=params.server_id,
            actor_id=params.actor_id,
            action=params.action,
            created_at=params.curr_time,
            expires_at=params.curr_time + params.ttl,
            targets=[FameCardTarget(card_id=resolved_card_id, target_id=uid) for uid in params.target_ids],
        )
        try:
            return await executors.insert_fame_card(session=session, card=card)
        except IntegrityError as err:
            if is_unique_violation(exc=err):
                raise DuplicateRecordError(f"Fame card '{resolved_card_id}' already exists") from err
            raise

    return await run_transaction(_write)


async def handle_delete_expired_fame_cards(*, curr_time: datetime) -> int:
    """Deletes expired fame cards as of `curr_time`."""
    params = CurrTimeInput(curr_time=curr_time)

    async def _write(session: AsyncSession) -> int:
        return await executors.delete_expired_fame_card_rows(session=session, curr_time=params.curr_time)

    return await run_transaction(_write)
