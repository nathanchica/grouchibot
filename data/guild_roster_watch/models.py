from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.common.models import Base, CreatedAtMixin, OptionalSnowflake, TimestampMixin, UTCDateTime
from domain.classicrank.constants import (
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)


class ServerGuildRosterWatchConfig(TimestampMixin, Base):
    """Per-server guild roster watch configuration isolated from `server_configs`."""

    __tablename__ = "server_guild_roster_watch_configs"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)

    guilds: Mapped[list["ServerGuildRosterWatchGuild"]] = relationship(
        back_populates="guild_roster_watch_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by=(
            "[ServerGuildRosterWatchGuild.created_at, "
            "ServerGuildRosterWatchGuild.sort_order, "
            "ServerGuildRosterWatchGuild.normalized_guild_name]"
        ),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("channel_id IS NULL OR channel_id > 0", name="channel_id_positive"),
    )

    @property
    def watched_guild_names(self) -> list[str]:
        """Returns configured watched guild names in loaded order."""
        return [guild.guild_name for guild in self.guilds]


class ServerGuildRosterWatchGuild(CreatedAtMixin, Base):
    """Guild registered for daily roster departure monitoring on a Discord server."""

    __tablename__ = "server_guild_roster_watch_guilds"

    server_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_guild_roster_watch_configs.server_id",
            ondelete="CASCADE",
            name="fk_guild_roster_watch_guilds_server_id",
        ),
        primary_key=True,
    )
    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), primary_key=True)
    normalized_guild_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    guild_name: Mapped[str] = mapped_column(String(CLASSICRANK_GUILD_NAME_MAX_LENGTH), nullable=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    baseline_snapshot_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    guild_roster_watch_config: Mapped["ServerGuildRosterWatchConfig"] = relationship(
        back_populates="guilds",
        lazy="raise",
    )
    baseline_snapshot: Mapped["ClassicRankGuildRosterSnapshotRecord"] = relationship(
        lazy="raise",
    )

    __table_args__ = (
        # Composite FK guarantees the baseline snapshot belongs to this exact world and guild.
        ForeignKeyConstraint(
            ["baseline_snapshot_id", "world", "normalized_guild_name"],
            [
                "classicrank_guild_roster_snapshots.id",
                "classicrank_guild_roster_snapshots.world",
                "classicrank_guild_roster_snapshots.normalized_guild_name",
            ],
            ondelete="RESTRICT",
            name="fk_guild_roster_watch_guilds_baseline",
        ),
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_guild_name ~ '[^[:space:]]'", name="guild_key_nonempty"),
        CheckConstraint("guild_name ~ '[^[:space:]]'", name="guild_name_nonempty"),
        Index("ix_guild_watch_guilds_server_order", "server_id", "sort_order", "normalized_guild_name"),
        Index("ix_guild_watch_guilds_world_key", "world", "normalized_guild_name"),
        Index("ix_guild_watch_guilds_baseline", "baseline_snapshot_id"),
    )


class GuildRosterWatchPostRecord(Base):
    """Per-server daily guild roster watch completion log used for grace-window idempotency."""

    __tablename__ = "guild_roster_watch_posts"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    utc_day: Mapped[date] = mapped_column(Date, primary_key=True)
    departed_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    missing_guild_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    posted_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("departed_count >= 0", name="departed_count_nonnegative"),
        CheckConstraint("missing_guild_count >= 0", name="missing_guild_count_nonneg"),
        # Supports index-only lookup of server_ids that already completed today's check.
        Index("ix_guild_roster_watch_posts_day_server", "utc_day", "server_id"),
    )
