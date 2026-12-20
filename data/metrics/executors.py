from collections.abc import Sequence
from datetime import date, datetime
from typing import Final

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from data.fame.models import FameMessage, FameTransaction
from data.metrics.constants import MetricActorType, MetricUserType
from data.metrics.models import UsageDailyActor, UsageDailyCounter, UsageDailySnapshot
from data.metrics.types import (
    ActorActivityInput,
    ActorDayRecord,
    CounterIncrementInput,
    DomainUsageTotals,
    GuildSnapshotInput,
)
from data.party.constants import PartyKind
from data.party.models import Party, PartyMember
from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.server_config.models import ServerConfig, ServerConfigRole

UPSERT_BATCH_SIZE: Final[int] = 1000


async def upsert_daily_counter_rows(
    *,
    session: AsyncSession,
    rows: Sequence[CounterIncrementInput],
    curr_time: datetime,
) -> int:
    """Atomically inserts or increments `usage_daily_counters` rows for a deduplicated batch.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rows: Deduplicated counter increment inputs.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        Number of counter rows upserted.
    """
    if not rows:
        return 0

    sorted_rows = sorted(
        rows,
        key=lambda item: (item.day, item.server_id, item.metric_key, item.user_type.value),
    )
    for start in range(0, len(sorted_rows), UPSERT_BATCH_SIZE):
        chunk = sorted_rows[start : start + UPSERT_BATCH_SIZE]
        values = [
            {
                "day": item.day,
                "server_id": item.server_id,
                "metric_key": item.metric_key,
                "user_type": item.user_type,
                "count": item.delta,
                "updated_at": curr_time,
            }
            for item in chunk
        ]
        insert_stmt = pg_insert(UsageDailyCounter).values(values)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=[
                UsageDailyCounter.day,
                UsageDailyCounter.server_id,
                UsageDailyCounter.metric_key,
                UsageDailyCounter.user_type,
            ],
            set_={
                "count": UsageDailyCounter.count + insert_stmt.excluded.count,
                "updated_at": curr_time,
            },
        )
        await session.execute(upsert_stmt)
    return len(sorted_rows)


async def upsert_daily_actor_rows(
    *,
    session: AsyncSession,
    rows: Sequence[ActorActivityInput],
) -> int:
    """Atomically inserts or merges `usage_daily_actors` rows for a deduplicated batch.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        rows: Deduplicated daily actor activity inputs.

    Returns:
        Number of actor rows upserted.
    """
    if not rows:
        return 0

    sorted_rows = sorted(rows, key=lambda item: (item.day, item.server_id, item.user_id))
    for start in range(0, len(sorted_rows), UPSERT_BATCH_SIZE):
        chunk = sorted_rows[start : start + UPSERT_BATCH_SIZE]
        values = [
            {
                "day": item.day,
                "server_id": item.server_id,
                "user_id": item.user_id,
                "user_type": item.user_type,
                "first_seen_at": item.first_seen_at if item.first_seen_at is not None else item.seen_at,
                "last_seen_at": item.seen_at,
            }
            for item in chunk
        ]
        insert_stmt = pg_insert(UsageDailyActor).values(values)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=[
                UsageDailyActor.day,
                UsageDailyActor.server_id,
                UsageDailyActor.user_id,
            ],
            set_={
                "user_type": case(
                    (
                        or_(
                            UsageDailyActor.user_type == MetricActorType.ADMIN.value,
                            insert_stmt.excluded.user_type == MetricActorType.ADMIN.value,
                        ),
                        MetricActorType.ADMIN.value,
                    ),
                    (
                        or_(
                            UsageDailyActor.user_type == MetricActorType.REGULAR.value,
                            insert_stmt.excluded.user_type == MetricActorType.REGULAR.value,
                        ),
                        MetricActorType.REGULAR.value,
                    ),
                    else_=insert_stmt.excluded.user_type,
                ),
                "first_seen_at": func.least(UsageDailyActor.first_seen_at, insert_stmt.excluded.first_seen_at),
                "last_seen_at": func.greatest(UsageDailyActor.last_seen_at, insert_stmt.excluded.last_seen_at),
            },
        )
        await session.execute(upsert_stmt)
    return len(sorted_rows)


async def upsert_daily_snapshot_rows(
    *,
    session: AsyncSession,
    day: date,
    guilds: Sequence[GuildSnapshotInput],
    curr_time: datetime,
) -> int:
    """Captures and upserts daily guild snapshots with active party/member and custom-config state.

    Args:
        session: Active SQLAlchemy async session inside a transaction.
        day: UTC calendar date for the snapshot.
        guilds: Deduplicated guild member reach inputs.
        curr_time: Current UTC timestamp used for non-expired party filtering and `captured_at`.

    Returns:
        Number of guild snapshot rows upserted.
    """
    if not guilds:
        return 0

    sorted_guilds = sorted(guilds, key=lambda item: item.server_id)
    server_ids = [item.server_id for item in sorted_guilds]

    # Exclude rotation rows so rotation rosters do not inflate standard party counts.
    party_count_rows = await session.execute(
        select(Party.server_id, func.count(Party.id))
        .where(
            Party.server_id.in_(server_ids),
            Party.party_kind == PartyKind.STANDARD,
        )
        .group_by(Party.server_id)
    )
    parties_by_server: dict[int, int] = {int(sid): int(cnt) for sid, cnt in party_count_rows.all()}

    member_count_rows = await session.execute(
        select(Party.server_id, func.count(PartyMember.user_id))
        .join(PartyMember, PartyMember.party_id == Party.id)
        .where(
            Party.server_id.in_(server_ids),
            Party.party_kind == PartyKind.STANDARD,
            or_(PartyMember.expires_at.is_(None), PartyMember.expires_at > curr_time),
        )
        .group_by(Party.server_id)
    )
    members_by_server: dict[int, int] = {int(sid): int(cnt) for sid, cnt in member_count_rows.all()}

    configured_rows = await session.scalars(
        select(ServerConfig.server_id).where(
            ServerConfig.server_id.in_(server_ids),
            or_(
                ServerConfig.fame_emoji_id.is_not(None),
                ServerConfig.defame_emoji_id.is_not(None),
                ServerConfig.party_divider_role_id.is_not(None),
                ServerConfig.embed_color != DEFAULT_EMBED_COLOR,
                select(ServerConfigRole.role_id).where(ServerConfigRole.server_id == ServerConfig.server_id).exists(),
            ),
        )
    )
    custom_servers: set[int] = {int(sid) for sid in configured_rows.all()}

    for start in range(0, len(sorted_guilds), UPSERT_BATCH_SIZE):
        chunk = sorted_guilds[start : start + UPSERT_BATCH_SIZE]
        values = [
            {
                "day": day,
                "server_id": item.server_id,
                "member_count": item.member_count,
                "active_parties": parties_by_server.get(item.server_id, 0),
                "active_party_members": members_by_server.get(item.server_id, 0),
                "has_custom_config": item.server_id in custom_servers,
                "captured_at": curr_time,
            }
            for item in chunk
        ]
        insert_stmt = pg_insert(UsageDailySnapshot).values(values)
        upsert_stmt = insert_stmt.on_conflict_do_update(
            index_elements=[UsageDailySnapshot.day, UsageDailySnapshot.server_id],
            set_={
                "member_count": insert_stmt.excluded.member_count,
                "active_parties": insert_stmt.excluded.active_parties,
                "active_party_members": insert_stmt.excluded.active_party_members,
                "has_custom_config": insert_stmt.excluded.has_custom_config,
                "captured_at": curr_time,
            },
        )
        await session.execute(upsert_stmt)
    return len(sorted_guilds)


async def select_usage_counters(
    *,
    session: AsyncSession,
    start_day: date,
    end_day: date,
    server_id: int | None = None,
    user_type: MetricUserType | None = None,
    metric_prefix: str | None = None,
) -> list[UsageDailyCounter]:
    """Selects `UsageDailyCounter` rows within `[start_day, end_day]` matching optional filters.

    Args:
        session: Active SQLAlchemy async session.
        start_day: Inclusive start UTC date.
        end_day: Inclusive end UTC date.
        server_id: Optional server filter (use `0` for global metrics, or `None` for all).
        user_type: Optional `MetricUserType` filter.
        metric_prefix: Optional prefix filter applied to `metric_key`.

    Returns:
        List of matching `UsageDailyCounter` rows ordered by `(day, server_id, metric_key, user_type)`.
    """
    statement = (
        select(UsageDailyCounter)
        .where(UsageDailyCounter.day >= start_day, UsageDailyCounter.day <= end_day)
        .execution_options(populate_existing=True)
    )
    if server_id is not None:
        statement = statement.where(UsageDailyCounter.server_id == server_id)
    if user_type is not None:
        statement = statement.where(UsageDailyCounter.user_type == user_type)
    if metric_prefix is not None:
        statement = statement.where(UsageDailyCounter.metric_key.startswith(metric_prefix, autoescape=True))
    statement = statement.order_by(
        UsageDailyCounter.day.asc(),
        UsageDailyCounter.server_id.asc(),
        UsageDailyCounter.metric_key.asc(),
        UsageDailyCounter.user_type.asc(),
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_usage_actors(
    *,
    session: AsyncSession,
    start_day: date,
    end_day: date,
    server_id: int | None = None,
    user_type: MetricActorType | None = None,
) -> list[UsageDailyActor]:
    """Selects `UsageDailyActor` rows within `[start_day, end_day]` matching optional filters.

    Args:
        session: Active SQLAlchemy async session.
        start_day: Inclusive start UTC date.
        end_day: Inclusive end UTC date.
        server_id: Optional server Discord snowflake ID filter.
        user_type: Optional `MetricActorType` filter.

    Returns:
        List of matching `UsageDailyActor` rows ordered by `(day, server_id, user_id)`.
    """
    statement = (
        select(UsageDailyActor)
        .where(UsageDailyActor.day >= start_day, UsageDailyActor.day <= end_day)
        .execution_options(populate_existing=True)
    )
    if server_id is not None:
        statement = statement.where(UsageDailyActor.server_id == server_id)
    if user_type is not None:
        statement = statement.where(UsageDailyActor.user_type == user_type)
    statement = statement.order_by(
        UsageDailyActor.day.asc(),
        UsageDailyActor.server_id.asc(),
        UsageDailyActor.user_id.asc(),
    )
    result = await session.scalars(statement)
    return list(result.all())


async def select_usage_snapshots(
    *,
    session: AsyncSession,
    start_day: date,
    end_day: date,
    server_id: int | None = None,
) -> list[UsageDailySnapshot]:
    """Selects `UsageDailySnapshot` rows within `[start_day, end_day]` matching optional filters.

    Args:
        session: Active SQLAlchemy async session.
        start_day: Inclusive start UTC date.
        end_day: Inclusive end UTC date.
        server_id: Optional server Discord snowflake ID filter.

    Returns:
        List of matching `UsageDailySnapshot` rows ordered by `(day, server_id)`.
    """
    statement = (
        select(UsageDailySnapshot)
        .where(UsageDailySnapshot.day >= start_day, UsageDailySnapshot.day <= end_day)
        .execution_options(populate_existing=True)
    )
    if server_id is not None:
        statement = statement.where(UsageDailySnapshot.server_id == server_id)
    statement = statement.order_by(UsageDailySnapshot.day.asc(), UsageDailySnapshot.server_id.asc())
    result = await session.scalars(statement)
    return list(result.all())


async def select_usage_counter_totals(
    *,
    session: AsyncSession,
    start_day: date,
    end_day: date,
    server_id: int | None = None,
    user_type: MetricUserType | None = None,
    exclude_user_type: MetricUserType | None = None,
    metric_prefix: str | None = None,
) -> dict[str, int]:
    """Aggregates `SUM(count)` by `metric_key` for `UsageDailyCounter` rows in `[start_day, end_day]`.

    Args:
        session: Active SQLAlchemy async session.
        start_day: Inclusive start UTC date.
        end_day: Inclusive end UTC date.
        server_id: Optional server filter (use `0` for global metrics, or `None` for all).
        user_type: Optional `MetricUserType` inclusion filter.
        exclude_user_type: Optional `MetricUserType` exclusion filter.
        metric_prefix: Optional prefix filter applied to `metric_key`.

    Returns:
        Dictionary mapping `metric_key` to summed counter total.
    """
    statement = select(UsageDailyCounter.metric_key, func.sum(UsageDailyCounter.count)).where(
        UsageDailyCounter.day >= start_day,
        UsageDailyCounter.day <= end_day,
    )
    if server_id is not None:
        statement = statement.where(UsageDailyCounter.server_id == server_id)
    if user_type is not None:
        statement = statement.where(UsageDailyCounter.user_type == user_type)
    if exclude_user_type is not None:
        statement = statement.where(UsageDailyCounter.user_type != exclude_user_type)
    if metric_prefix is not None:
        statement = statement.where(UsageDailyCounter.metric_key.startswith(metric_prefix, autoescape=True))
    statement = statement.group_by(UsageDailyCounter.metric_key).order_by(UsageDailyCounter.metric_key.asc())
    rows = await session.execute(statement)
    return {str(metric_key): int(total) for metric_key, total in rows.all()}


async def select_usage_actor_days(
    *,
    session: AsyncSession,
    start_day: date,
    end_day: date,
    server_id: int | None = None,
    user_type: MetricActorType | None = None,
) -> list[ActorDayRecord]:
    """Selects deduplicated `(day, user_id)` pairs with resolved daily actor precedence in `[start_day, end_day]`.

    Args:
        session: Active SQLAlchemy async session.
        start_day: Inclusive start UTC date.
        end_day: Inclusive end UTC date.
        server_id: Optional server Discord snowflake ID filter.
        user_type: Optional `MetricActorType` filter.

    Returns:
        List of `ActorDayRecord` entries ordered by `(day, user_id)`.
    """
    priority_expr = case(
        (UsageDailyActor.user_type == MetricActorType.ADMIN.value, 2),
        (UsageDailyActor.user_type == MetricActorType.REGULAR.value, 1),
        else_=0,
    )
    statement = select(
        UsageDailyActor.day,
        UsageDailyActor.user_id,
        func.max(priority_expr),
    ).where(UsageDailyActor.day >= start_day, UsageDailyActor.day <= end_day)
    if server_id is not None:
        statement = statement.where(UsageDailyActor.server_id == server_id)
    if user_type is not None:
        statement = statement.where(UsageDailyActor.user_type == user_type)
    statement = statement.group_by(UsageDailyActor.day, UsageDailyActor.user_id).order_by(
        UsageDailyActor.day.asc(),
        UsageDailyActor.user_id.asc(),
    )
    rows = await session.execute(statement)
    priority_to_type = {
        2: MetricActorType.ADMIN,
        1: MetricActorType.REGULAR,
        0: MetricActorType.UNKNOWN,
    }
    return [
        ActorDayRecord(
            day=day,
            user_id=int(user_id),
            user_type=priority_to_type.get(int(priority), MetricActorType.UNKNOWN),
        )
        for day, user_id, priority in rows.all()
    ]


async def select_domain_usage_totals(
    *,
    session: AsyncSession,
    start_time: datetime,
    end_time: datetime,
    curr_time: datetime,
    server_id: int | None = None,
) -> DomainUsageTotals:
    """Aggregates fame and party domain totals over `[start_time, end_time)`.

    Args:
        session: Active SQLAlchemy async session.
        start_time: Inclusive UTC start timestamp for fame window queries.
        end_time: Exclusive UTC end timestamp for fame window queries.
        curr_time: Current UTC timestamp used to exclude expired temporary party members.
        server_id: Optional server Discord snowflake ID filter.

    Returns:
        A `DomainUsageTotals` summary dataclass.
    """
    tx_filters: list[ColumnElement[bool]] = [
        FameTransaction.timestamp >= start_time,
        FameTransaction.timestamp < end_time,
    ]
    msg_filters: list[ColumnElement[bool]] = [
        FameMessage.created_at >= start_time,
        FameMessage.created_at < end_time,
    ]
    # Only standard parties count toward standard party domain totals.
    party_filters: list[ColumnElement[bool]] = [Party.party_kind == PartyKind.STANDARD]
    if server_id is not None:
        tx_filters.append(FameTransaction.server_id == server_id)
        msg_filters.append(FameMessage.server_id == server_id)
        party_filters.append(Party.server_id == server_id)

    tx_source_rows = await session.execute(
        select(FameTransaction.source, func.count(FameTransaction.id))
        .where(*tx_filters)
        .group_by(FameTransaction.source)
        .order_by(FameTransaction.source.asc())
    )
    fame_by_source = tuple((str(src.value if hasattr(src, "value") else src), int(cnt)) for src, cnt in tx_source_rows)

    unique_counts = (
        await session.execute(
            select(
                func.count(func.distinct(FameTransaction.giver_id)),
                func.count(func.distinct(FameTransaction.receiver_id)),
            ).where(*tx_filters)
        )
    ).one()
    unique_givers = int(unique_counts[0] or 0)
    unique_receivers = int(unique_counts[1] or 0)

    msg_stats = (
        await session.execute(
            select(
                func.count(FameMessage.message_id),
                func.avg(FameMessage.join_count),
            ).where(*msg_filters)
        )
    ).one()
    fame_messages_created = int(msg_stats[0] or 0)
    avg_joins = float(msg_stats[1] or 0.0)

    party_cat_rows = await session.execute(
        select(Party.category, func.count(Party.id))
        .where(*party_filters)
        .group_by(Party.category)
        .order_by(Party.category.asc())
    )
    parties_by_category = tuple(
        (str(cat.value if hasattr(cat, "value") else cat), int(cnt)) for cat, cnt in party_cat_rows
    )

    member_filters: list[ColumnElement[bool]] = [
        Party.party_kind == PartyKind.STANDARD,
        or_(PartyMember.expires_at.is_(None), PartyMember.expires_at > curr_time),
    ]
    if server_id is not None:
        member_filters.append(Party.server_id == server_id)
    active_party_members = int(
        (
            await session.scalar(
                select(func.count(PartyMember.user_id))
                .join(Party, PartyMember.party_id == Party.id)
                .where(*member_filters)
            )
        )
        or 0
    )

    return DomainUsageTotals(
        fame_transactions_by_source=fame_by_source,
        unique_fame_givers=unique_givers,
        unique_fame_receivers=unique_receivers,
        fame_messages_created=fame_messages_created,
        avg_fame_message_joins=avg_joins,
        active_parties_by_category=parties_by_category,
        active_party_members=active_party_members,
    )
