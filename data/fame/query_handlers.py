from datetime import timedelta

from data import client
from data.common.clock import pin_clock, utc_now
from data.common.pagination import compute_page_bounds
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import (
    normalize_nonempty_str,
    normalize_snowflake,
    normalize_uuid,
    validate_bool,
    validate_int,
    validate_positive_int,
    validate_positive_timedelta,
)
from data.fame import executors
from data.fame.constants import DEFAULT_FAME_BOARD_LOOKBACK, DEFAULT_FAME_BOARD_PAGE_SIZE
from data.fame.models import FameCard, UserFameTotal
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage


async def handle_get_user_fame_total(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
) -> UserFameTotal | None:
    """Validates IDs and fetches a user's `UserFameTotal` row for `server_id`."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")

    async with client.get_session() as session:
        return await executors.select_user_fame_total(
            session=session,
            server_id=normalized_server_id,
            user_id=normalized_user_id,
        )


async def handle_get_user_fame_totals(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_FAME_BOARD_PAGE_SIZE,
    lookback: timedelta = DEFAULT_FAME_BOARD_LOOKBACK,
) -> UserFameTotalsPage:
    """Validates pagination/lookback inputs and loads ranked server fame totals with deltas."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_page = validate_int(page, field_name="page")
    validated_page_size = validate_positive_int(page_size, field_name="page_size")
    validated_lookback = validate_positive_timedelta(lookback, field_name="lookback")
    cutoff = utc_now() - validated_lookback

    async with client.get_session() as session:
        total_count = await executors.count_server_fame_totals(
            session=session,
            server_id=normalized_server_id,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=validated_page,
            page_size=validated_page_size,
        )
        if bounds.total_count == 0:
            return UserFameTotalsPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        rows = await executors.select_server_fame_totals_page(
            session=session,
            server_id=normalized_server_id,
            offset=bounds.offset,
            limit=bounds.page_size,
        )
        if not rows:
            return UserFameTotalsPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=bounds.total_count,
                total_pages=bounds.total_pages,
            )

        deltas_by_user = await executors.select_fame_deltas_for_users(
            session=session,
            server_id=normalized_server_id,
            user_ids=[uid for uid, _ in rows],
            since=cutoff,
        )

    entries = tuple(
        sorted(
            (
                UserFameTotalEntry(
                    user_id=uid,
                    total_fame=total_fame,
                    delta=deltas_by_user.get(uid, 0),
                )
                for uid, total_fame in rows
            ),
            key=lambda entry: (-entry.total_fame, entry.user_id),
        )
    )
    return UserFameTotalsPage(
        entries=entries,
        page=bounds.page,
        page_size=bounds.page_size,
        total_count=bounds.total_count,
        total_pages=bounds.total_pages,
    )


async def handle_has_fame_transaction(
    *,
    server_id: SnowflakeInput,
    idempotency_key: str,
) -> bool:
    """Validates inputs and checks whether a fame transaction exists for `idempotency_key`."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_key = normalize_nonempty_str(idempotency_key, field_name="idempotency_key")

    async with client.get_session() as session:
        return await executors.select_fame_transaction_exists(
            session=session,
            server_id=normalized_server_id,
            idempotency_key=normalized_key,
        )


async def handle_get_fame_card(
    *,
    card_id: UUIDInput,
    include_expired: bool = False,
) -> FameCard | None:
    """Validates `card_id` and returns the matching `FameCard` if present and active."""
    normalized_card_id = normalize_uuid(card_id, field_name="card_id")
    validated_include_expired = validate_bool(include_expired, field_name="include_expired")

    with pin_clock() as now:
        async with client.get_session() as session:
            card = await executors.select_fame_card(
                session=session,
                card_id=normalized_card_id,
                include_expired=validated_include_expired,
            )
    if card is None:
        return None
    if not validated_include_expired and card.expires_at <= now:
        return None
    return card
