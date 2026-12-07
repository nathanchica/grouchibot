from collections.abc import Iterable, Mapping
from datetime import timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import pin_clock, utc_now
from data.common.errors import DuplicateRecordError, is_unique_violation
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import (
    normalize_optional_nonempty_str,
    normalize_optional_source_id,
    normalize_snowflake,
    normalize_snowflakes,
    normalize_uuid,
    validate_int,
    validate_positive_int,
    validate_positive_timedelta,
)
from data.fame import executors
from data.fame.constants import (
    DEFAULT_FAME_CARD_TTL,
    FameCardAction,
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameCard, FameCardTarget, FameTransaction
from data.fame.validators import (
    validate_fame_card_action,
    validate_fame_source,
    validate_fame_transaction_type,
)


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
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_giver_id = normalize_snowflake(giver_id, field_name="giver_id")
    deduped_receivers = normalize_snowflakes(receiver_ids, field_name="receiver_id", param_name="receiver_ids")
    if not deduped_receivers:
        raise ValueError("receiver_ids must contain at least one target user ID")
    if normalized_giver_id in deduped_receivers:
        raise ValueError("giver_id cannot be included in receiver_ids")

    validated_amount = validate_positive_int(amount, field_name="amount")
    delta = validate_int(sign * validated_amount, field_name="amount")
    validated_source = validate_fame_source(source)
    normalized_source_id = normalize_optional_source_id(source_id, field_name="source_id")
    normalized_idempotency_key = normalize_optional_nonempty_str(idempotency_key, field_name="idempotency_key")
    with pin_clock() as now:
        transactions = [
            FameTransaction(
                server_id=normalized_server_id,
                giver_id=normalized_giver_id,
                receiver_id=receiver_id,
                amount=delta,
                transaction_type=FameTransactionType.STANDARD,
                source=validated_source,
                source_id=normalized_source_id,
                idempotency_key=normalized_idempotency_key,
                timestamp=now,
            )
            for receiver_id in deduped_receivers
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
                server_id=normalized_server_id,
                user_ids=deduped_receivers,
                delta=delta,
            )

    return {uid: totals_by_user.get(uid, delta) for uid in deduped_receivers}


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
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_giver_id = normalize_snowflake(giver_id, field_name="giver_id")
    if not isinstance(fame_by_user_id, Mapping):
        raise TypeError("fame_by_user_id must be a mapping of user_id to total_fame")

    normalized_targets: dict[int, int] = {}
    for raw_uid, raw_total in fame_by_user_id.items():
        uid = normalize_snowflake(raw_uid, field_name="user_id")
        if uid in normalized_targets:
            raise ValueError(f"Duplicate target user_id {uid} in fame_by_user_id")
        normalized_targets[uid] = validate_int(raw_total, field_name="fame")

    if not normalized_targets:
        raise ValueError("fame_by_user_id must contain at least one target user")

    validated_source = validate_fame_source(source)
    validated_tx_type = validate_fame_transaction_type(transaction_type)
    if validated_tx_type == FameTransactionType.STANDARD and normalized_giver_id in normalized_targets:
        raise ValueError("giver_id cannot be included in fame_by_user_id for standard transactions")

    normalized_source_id = normalize_optional_source_id(source_id, field_name="source_id")
    normalized_idempotency_key = normalize_optional_nonempty_str(idempotency_key, field_name="idempotency_key")
    with pin_clock() as now:
        async with client.get_transaction() as session:
            previous_totals = await executors.overwrite_user_fame_totals(
                session=session,
                server_id=normalized_server_id,
                fame_by_user_id=normalized_targets,
            )
            transactions = [
                FameTransaction(
                    server_id=normalized_server_id,
                    giver_id=normalized_giver_id,
                    receiver_id=uid,
                    amount=new_total - previous_totals.get(uid, 0),
                    transaction_type=validated_tx_type,
                    source=validated_source,
                    source_id=normalized_source_id,
                    idempotency_key=normalized_idempotency_key,
                    timestamp=now,
                )
                for uid, new_total in normalized_targets.items()
            ]
            try:
                await executors.insert_fame_transactions(session=session, transactions=transactions)
            except IntegrityError as err:
                if is_unique_violation(exc=err):
                    raise DuplicateRecordError("Duplicate fame transaction record") from err
                raise

    return dict(normalized_targets)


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
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_actor_id = normalize_snowflake(actor_id, field_name="actor_id")
    deduped_targets = normalize_snowflakes(target_ids, field_name="target_id", param_name="target_ids")
    if not deduped_targets:
        raise ValueError("target_ids must contain at least one target user ID")

    validated_action = validate_fame_card_action(action)
    validated_ttl = validate_positive_timedelta(ttl, field_name="ttl")
    resolved_card_id = uuid4() if card_id is None else normalize_uuid(card_id, field_name="card_id")
    now = utc_now()

    card = FameCard(
        card_id=resolved_card_id,
        server_id=normalized_server_id,
        actor_id=normalized_actor_id,
        action=validated_action,
        created_at=now,
        expires_at=now + validated_ttl,
        targets=[FameCardTarget(card_id=resolved_card_id, target_id=uid) for uid in deduped_targets],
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
    async with client.get_transaction() as session:
        return await executors.delete_expired_fame_card_rows(session=session)
