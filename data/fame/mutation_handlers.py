from collections.abc import Iterable, Mapping
from datetime import timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import pin_clock
from data.common.errors import DuplicateRecordError, is_unique_violation
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import MAX_BIGINT, MIN_BIGINT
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
        source_id=source_id,
        idempotency_key=idempotency_key,
    )
    delta = params.delta
    resolved_key = params.resolved_idempotency_key

    with pin_clock() as now:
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
                timestamp=now,
            )
            for receiver_id in params.receiver_ids
        ]

        async with client.get_transaction() as session:
            try:
                await executors.insert_fame_transactions(session=session, transactions=transactions)
            except IntegrityError as err:
                if is_unique_violation(exc=err):
                    raise DuplicateRecordError("Duplicate fame transaction record") from err
                raise
            totals_by_user = await executors.increment_user_fame_totals(
                session=session,
                server_id=params.server_id,
                user_ids=params.receiver_ids,
                delta=delta,
            )

    return {uid: totals_by_user.get(uid, delta) for uid in params.receiver_ids}


async def handle_set_users_fame(
    *,
    server_id: SnowflakeInput,
    giver_id: SnowflakeInput,
    fame_by_user_id: Mapping[SnowflakeInput, int],
    source: FameSource | str,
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
        transaction_type=transaction_type,
        source_id=source_id,
        idempotency_key=idempotency_key,
    )
    resolved_key = params.resolved_idempotency_key

    with pin_clock() as now:
        async with client.get_transaction() as session:
            previous_totals = await executors.overwrite_user_fame_totals(
                session=session,
                server_id=params.server_id,
                fame_by_user_id=params.fame_by_user_id,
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
                    timestamp=now,
                )
                for uid, new_total in params.fame_by_user_id.items()
            ]
            try:
                await executors.insert_fame_transactions(session=session, transactions=transactions)
            except IntegrityError as err:
                if is_unique_violation(exc=err):
                    raise DuplicateRecordError("Duplicate fame transaction record") from err
                raise

    return dict(params.fame_by_user_id)


async def handle_create_fame_card(
    *,
    server_id: SnowflakeInput,
    actor_id: SnowflakeInput,
    target_ids: Iterable[SnowflakeInput],
    action: FameCardAction | str = FameCardAction.RAISE,
    ttl: timedelta = DEFAULT_FAME_CARD_TTL,
    card_id: UUIDInput | None = None,
) -> FameCard:
    """Validates fame card metadata and targets, then persists the `FameCard` transactionally."""
    params = CreateFameCardInput(
        server_id=server_id,
        actor_id=actor_id,
        target_ids=target_ids,
        action=action,
        ttl=ttl,
        card_id=card_id,
    )
    resolved_card_id = uuid4() if params.card_id is None else params.card_id

    with pin_clock() as now:
        card = FameCard(
            card_id=resolved_card_id,
            server_id=params.server_id,
            actor_id=params.actor_id,
            action=params.action,
            created_at=now,
            expires_at=now + params.ttl,
            targets=[FameCardTarget(card_id=resolved_card_id, target_id=uid) for uid in params.target_ids],
        )

        async with client.get_transaction() as session:
            try:
                return await executors.insert_fame_card(session=session, card=card)
            except IntegrityError as err:
                if is_unique_violation(exc=err):
                    raise DuplicateRecordError(f"Fame card '{resolved_card_id}' already exists") from err
                raise


async def handle_delete_expired_fame_cards() -> int:
    """Deletes expired fame cards as of the current UTC timestamp."""
    with pin_clock():
        async with client.get_transaction() as session:
            return await executors.delete_expired_fame_card_rows(session=session)
