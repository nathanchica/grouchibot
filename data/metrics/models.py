from datetime import date, datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, Index, String, desc, func, text
from sqlalchemy.orm import Mapped, mapped_column

from data.common.models import Base, UTCDateTime, str_enum_column
from data.metrics.constants import (
    METRIC_KEY_MAX_LENGTH,
    METRIC_KEY_PATTERN,
    MetricActorType,
    MetricUserType,
)


class UsageDailyCounter(Base):
    """Daily rolled-up usage and efficiency counters stored in `usage_daily_counters`."""

    __tablename__ = "usage_daily_counters"

    day: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    metric_key: Mapped[str] = mapped_column(String(METRIC_KEY_MAX_LENGTH), primary_key=True, nullable=False)
    user_type: Mapped[MetricUserType] = mapped_column(
        str_enum_column(MetricUserType, constraint_name="user_type"),
        primary_key=True,
        nullable=False,
    )
    count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id >= 0", name="server_id_nonnegative"),
        CheckConstraint(f"metric_key ~ '{METRIC_KEY_PATTERN}'", name="metric_key_format"),
        CheckConstraint("count >= 0", name="count_nonnegative"),
        Index("ix_usage_daily_counters_day_metric", "day", "metric_key", "user_type"),
        Index("ix_usage_daily_counters_server_day", "server_id", desc("day")),
    )


class UsageDailyActor(Base):
    """Deduplicated daily active user record per server stored in `usage_daily_actors`."""

    __tablename__ = "usage_daily_actors"

    day: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_type: Mapped[MetricActorType] = mapped_column(
        str_enum_column(MetricActorType, constraint_name="user_type"),
        nullable=False,
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("last_seen_at >= first_seen_at", name="last_seen_after_first_seen"),
        Index("ix_usage_daily_actors_day_user_type", "day", "user_type", "user_id"),
        Index("ix_usage_daily_actors_user_day", "user_id", "day"),
    )


class UsageDailySnapshot(Base):
    """Daily per-server reach and state snapshot stored in `usage_daily_snapshots`."""

    __tablename__ = "usage_daily_snapshots"

    day: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    member_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    active_parties: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    active_party_members: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    has_custom_config: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    captured_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("member_count >= 0", name="member_count_nonnegative"),
        CheckConstraint("active_parties >= 0", name="active_parties_nonnegative"),
        CheckConstraint("active_party_members >= 0", name="active_party_members_nonnegative"),
    )
