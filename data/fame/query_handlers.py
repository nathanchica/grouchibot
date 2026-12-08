from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from data.common.pagination import compute_page_bounds
from data.common.retry import run_read
from data.common.types import SnowflakeInput, UUIDInput
from data.fame import executors
from data.fame.constants import DEFAULT_FAME_BOARD_LOOKBACK, DEFAULT_FAME_BOARD_PAGE_SIZE
from data.fame.models import FameCard, UserFameTotal
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from data.fame.validators import (
    GetFameCardInput,
    GetUserFameTotalInput,
    GetUserFameTotalsInput,
    HasFameTransactionInput,
)


async def handle_get_user_fame_total(
    *,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
) -> UserFameTotal | None:
    """Validates IDs and fetches a user's `UserFameTotal` row for `server_id`."""
    params = GetUserFameTotalInput(server_id=server_id, user_id=user_id)

    async def _read(session: AsyncSession) -> UserFameTotal | None:
        return await executors.select_user_fame_total(
            session=session,
            server_id=params.server_id,
            user_id=params.user_id,
        )

    return await run_read(_read)


async def handle_get_user_fame_totals(
    *,
    server_id: SnowflakeInput,
    curr_time: datetime,
    page: int = 0,
    page_size: int = DEFAULT_FAME_BOARD_PAGE_SIZE,
    lookback: timedelta = DEFAULT_FAME_BOARD_LOOKBACK,
) -> UserFameTotalsPage:
    """Validates pagination/lookback inputs and loads ranked server fame totals with deltas."""
    params = GetUserFameTotalsInput(
        server_id=server_id,
        curr_time=curr_time,
        page=page,
        page_size=page_size,
        lookback=lookback,
    )

    cutoff = params.curr_time - params.lookback

    async def _read(session: AsyncSession) -> UserFameTotalsPage:
        total_count = await executors.count_server_fame_totals(
            session=session,
            server_id=params.server_id,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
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
            server_id=params.server_id,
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
            server_id=params.server_id,
            user_ids=[uid for uid, _ in rows],
            since=cutoff,
            until=params.curr_time,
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

    return await run_read(_read)


async def handle_has_fame_transaction(
    *,
    server_id: SnowflakeInput,
    idempotency_key: str,
) -> bool:
    """Validates inputs and checks whether a fame transaction exists for `idempotency_key`."""
    params = HasFameTransactionInput(server_id=server_id, idempotency_key=idempotency_key)

    async def _read(session: AsyncSession) -> bool:
        return await executors.select_fame_transaction_exists(
            session=session,
            server_id=params.server_id,
            idempotency_key=params.idempotency_key,
        )

    return await run_read(_read)


async def handle_get_fame_card(
    *,
    card_id: UUIDInput,
    curr_time: datetime,
    include_expired: bool = False,
) -> FameCard | None:
    """Validates `card_id` and returns the matching `FameCard` if present and active."""
    params = GetFameCardInput(card_id=card_id, curr_time=curr_time, include_expired=include_expired)

    async def _read(session: AsyncSession) -> FameCard | None:
        return await executors.select_fame_card(
            session=session,
            card_id=params.card_id,
            curr_time=params.curr_time,
            include_expired=params.include_expired,
        )

    card = await run_read(_read)
    if card is None:
        return None
    if not params.include_expired and card.expires_at <= params.curr_time:
        return None
    return card
