from datetime import date, datetime
from typing import Self

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, Index, String, Text, desc, func
from sqlalchemy.orm import Mapped, mapped_column

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from data.classicrank.types import ClassicRankCharacter
from data.common.models import Base, TimestampMixin, UTCDateTime


class ClassicRankCharacterRecord(TimestampMixin, Base):
    """Cached ClassicRank character snapshot persisted in `classicrank_characters`."""

    __tablename__ = "classicrank_characters"

    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), primary_key=True)
    normalized_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(String(CLASSICRANK_CHARACTER_NAME_MAX_LENGTH), nullable=False)
    display_name: Mapped[str] = mapped_column(String(CLASSICRANK_CHARACTER_NAME_MAX_LENGTH), nullable=False)
    level: Mapped[int] = mapped_column(BigInteger, nullable=False)
    job: Mapped[str | None] = mapped_column(String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH), nullable=True, default=None)
    job_tier: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    job_tier_label: Mapped[str | None] = mapped_column(
        String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    family: Mapped[str | None] = mapped_column(String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH), nullable=True, default=None)
    fame: Mapped[int] = mapped_column(BigInteger, nullable=False)
    overall_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    job_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    fame_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_checked: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    level_updated: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    profile_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    guild_name: Mapped[str | None] = mapped_column(
        String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    source_as_of: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_name ~ '[^[:space:]]'", name="normalized_name_nonempty"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint("display_name ~ '[^[:space:]]'", name="display_name_nonempty"),
        CheckConstraint("level >= 0", name="level_nonnegative"),
        CheckConstraint("job IS NULL OR job ~ '[^[:space:]]'", name="job_nonempty"),
        CheckConstraint("job_tier IS NULL OR job_tier >= 0", name="job_tier_nonnegative"),
        CheckConstraint("job_tier_label IS NULL OR job_tier_label ~ '[^[:space:]]'", name="job_tier_label_nonempty"),
        CheckConstraint("family IS NULL OR family ~ '[^[:space:]]'", name="family_nonempty"),
        CheckConstraint("overall_rank IS NULL OR overall_rank > 0", name="overall_rank_positive"),
        CheckConstraint("job_rank IS NULL OR job_rank > 0", name="job_rank_positive"),
        CheckConstraint("fame_rank IS NULL OR fame_rank > 0", name="fame_rank_positive"),
        CheckConstraint("photo_url IS NULL OR photo_url ~ '[^[:space:]]'", name="photo_url_nonempty"),
        CheckConstraint("profile_url IS NULL OR profile_url ~ '[^[:space:]]'", name="profile_url_nonempty"),
        CheckConstraint("guild_name IS NULL OR guild_name ~ '[^[:space:]]'", name="guild_name_nonempty"),
        Index("ix_classicrank_characters_world_fetched_at", "world", "fetched_at"),
    )

    def to_character(self) -> ClassicRankCharacter:
        """Converts this persisted ORM row into a frozen `ClassicRankCharacter` snapshot."""
        return ClassicRankCharacter(
            world=self.world,
            name=self.name,
            display_name=self.display_name,
            level=self.level,
            job=self.job,
            job_tier=self.job_tier,
            job_tier_label=self.job_tier_label,
            family=self.family,
            fame=self.fame,
            overall_rank=self.overall_rank,
            job_rank=self.job_rank,
            fame_rank=self.fame_rank,
            photo_url=self.photo_url,
            verified=self.verified,
            last_checked=self.last_checked,
            level_updated=self.level_updated,
            profile_url=self.profile_url,
            guild_name=self.guild_name,
        )

    def clone(self) -> Self:
        """Returns a detached copy so callers cannot mutate cached ORM state."""
        return type(self)(
            world=self.world,
            normalized_name=self.normalized_name,
            name=self.name,
            display_name=self.display_name,
            level=self.level,
            job=self.job,
            job_tier=self.job_tier,
            job_tier_label=self.job_tier_label,
            family=self.family,
            fame=self.fame,
            overall_rank=self.overall_rank,
            job_rank=self.job_rank,
            fame_rank=self.fame_rank,
            photo_url=self.photo_url,
            verified=self.verified,
            last_checked=self.last_checked,
            level_updated=self.level_updated,
            profile_url=self.profile_url,
            guild_name=self.guild_name,
            source_as_of=self.source_as_of,
            fetched_at=self.fetched_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class ClassicRankDailyHistoryRecord(Base):
    """Daily UTC character snapshot persisted in `classicrank_character_daily_history`."""

    __tablename__ = "classicrank_character_daily_history"

    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), primary_key=True)
    normalized_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    utc_day: Mapped[date] = mapped_column(Date, primary_key=True)
    level: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fame: Mapped[int] = mapped_column(BigInteger, nullable=False)
    overall_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_name ~ '[^[:space:]]'", name="normalized_name_nonempty"),
        CheckConstraint("level >= 0", name="level_nonnegative"),
        CheckConstraint("overall_rank IS NULL OR overall_rank > 0", name="overall_rank_positive"),
        # Supports fast lookup of the most recent prior snapshot and future time-series charts.
        Index("ix_classicrank_daily_history_lookup", "world", "normalized_name", desc("utc_day")),
    )


class DailyLevelupPostRecord(Base):
    """Per-server daily reset announcement log used for grace-window idempotency."""

    __tablename__ = "daily_levelup_posts"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    utc_day: Mapped[date] = mapped_column(Date, primary_key=True)
    levelup_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    posted_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("levelup_count >= 0", name="levelup_count_nonnegative"),
        # Supports index-only lookup of server_ids that already posted for a given UTC day.
        Index("ix_daily_levelup_posts_day_server", "utc_day", "server_id"),
    )
