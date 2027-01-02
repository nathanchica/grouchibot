from datetime import date, datetime
from typing import Self

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Double,
    ForeignKeyConstraint,
    Identity,
    Index,
    String,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import Base, TimestampMixin, UTCDateTime, str_enum_column
from domain.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
    ClassicRankGuildSnapshotKind,
)
from domain.classicrank.models import (
    ClassicRankCharacter,
    ClassicRankGuild,
    ClassicRankGuildPower,
    ClassicRankGuildRosterMember,
)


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


class ClassicRankGuildRecord(TimestampMixin, Base):
    """Latest ClassicRank guild metadata persisted in `classicrank_guilds`."""

    __tablename__ = "classicrank_guilds"

    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), primary_key=True)
    normalized_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(String(CLASSICRANK_GUILD_NAME_MAX_LENGTH), nullable=False)
    display_name: Mapped[str | None] = mapped_column(
        String(CLASSICRANK_GUILD_NAME_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    classicrank_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    game_guild_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    emblem_image_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    guild_masters: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )
    guild_type: Mapped[str | None] = mapped_column(
        String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    claimed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    capacity: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    members: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    active_7d: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    total_level: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    average_level: Mapped[float | None] = mapped_column(Double, nullable=True, default=None)
    top15_average_level: Mapped[float | None] = mapped_column(Double, nullable=True, default=None)
    levels_7d: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    guild_power_score: Mapped[float | None] = mapped_column(Double, nullable=True, default=None)
    guild_power_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    guild_power_world_rank: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    guild_power_rank_yesterday: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    source_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())

    roster_members: Mapped[list["ClassicRankGuildRosterMemberRecord"]] = relationship(
        back_populates="guild",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[ClassicRankGuildRosterMemberRecord.normalized_name]",
    )

    __table_args__ = (
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_name ~ '[^[:space:]]'", name="normalized_name_nonempty"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint("display_name IS NULL OR display_name ~ '[^[:space:]]'", name="display_name_nonempty"),
        CheckConstraint("classicrank_id IS NULL OR classicrank_id > 0", name="classicrank_id_positive"),
        CheckConstraint("game_guild_id IS NULL OR game_guild_id > 0", name="game_guild_id_positive"),
        CheckConstraint(
            "emblem_image_url IS NULL OR emblem_image_url ~ '[^[:space:]]'",
            name="emblem_image_url_nonempty",
        ),
        CheckConstraint("guild_type IS NULL OR guild_type ~ '[^[:space:]]'", name="guild_type_nonempty"),
        CheckConstraint("capacity IS NULL OR capacity >= 0", name="capacity_nonnegative"),
        CheckConstraint("members >= 0", name="members_nonnegative"),
        CheckConstraint("active_7d IS NULL OR active_7d >= 0", name="active_7d_nonnegative"),
        CheckConstraint("total_level IS NULL OR total_level >= 0", name="total_level_nonnegative"),
        CheckConstraint(
            "average_level IS NULL OR (average_level >= 0 AND average_level < 'Infinity'::double precision)",
            name="avg_level_nonnegative",
        ),
        CheckConstraint(
            "top15_average_level IS NULL OR "
            "(top15_average_level >= 0 AND top15_average_level < 'Infinity'::double precision)",
            name="top15_avg_level_nonneg",
        ),
        CheckConstraint("levels_7d IS NULL OR levels_7d >= 0", name="levels_7d_nonnegative"),
        CheckConstraint(
            "guild_power_score IS NULL OR "
            "(guild_power_score >= 0 AND guild_power_score < 'Infinity'::double precision)",
            name="gp_score_nonnegative",
        ),
        CheckConstraint("guild_power_rank IS NULL OR guild_power_rank > 0", name="gp_rank_positive"),
        CheckConstraint("guild_power_world_rank IS NULL OR guild_power_world_rank > 0", name="gp_world_rank_positive"),
        CheckConstraint(
            "guild_power_rank_yesterday IS NULL OR guild_power_rank_yesterday > 0",
            name="gp_rank_yday_pos",
        ),
        CheckConstraint("url IS NULL OR url ~ '[^[:space:]]'", name="url_nonempty"),
        Index("ix_classicrank_guilds_world_fetched_at", "world", "fetched_at"),
    )

    def to_guild(self, *, include_roster: bool = False) -> ClassicRankGuild:
        """Converts this ORM row into a frozen `ClassicRankGuild` snapshot."""
        power: ClassicRankGuildPower | None = None
        if (
            self.guild_power_score is not None
            or self.guild_power_rank is not None
            or self.guild_power_world_rank is not None
            or self.guild_power_rank_yesterday is not None
        ):
            power = ClassicRankGuildPower(
                score=self.guild_power_score,
                rank=self.guild_power_rank,
                world_rank=self.guild_power_world_rank,
                rank_yesterday=self.guild_power_rank_yesterday,
            )
        roster = tuple(member.to_member() for member in self.roster_members) if include_roster else ()
        return ClassicRankGuild(
            world=self.world,
            name=self.name,
            members=self.members,
            display_name=self.display_name,
            classicrank_id=self.classicrank_id,
            game_guild_id=self.game_guild_id,
            emblem_image_url=self.emblem_image_url,
            guild_masters=tuple(self.guild_masters or ()),
            guild_type=self.guild_type,
            claimed=self.claimed,
            verified=self.verified,
            capacity=self.capacity,
            active_7d=self.active_7d,
            total_level=self.total_level,
            average_level=self.average_level,
            top15_average_level=self.top15_average_level,
            levels_7d=self.levels_7d,
            guild_power=power,
            url=self.url,
            updated_at=self.source_updated_at,
            roster=roster,
        )


class ClassicRankGuildRosterMemberRecord(Base):
    """Latest full guild roster member row persisted in `classicrank_guild_roster_members`."""

    __tablename__ = "classicrank_guild_roster_members"

    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), primary_key=True)
    normalized_guild_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    normalized_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(String(CLASSICRANK_CHARACTER_NAME_MAX_LENGTH), nullable=False)
    level: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    job: Mapped[str | None] = mapped_column(String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH), nullable=True, default=None)
    role: Mapped[str | None] = mapped_column(String(CLASSICRANK_TEXT_FIELD_MAX_LENGTH), nullable=True, default=None)
    guild_master: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    joined_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    seen_in_game: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    last_seen: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    levels_7d: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    probably_left: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    guild: Mapped["ClassicRankGuildRecord"] = relationship(
        back_populates="roster_members",
        lazy="raise",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["world", "normalized_guild_name"],
            ["classicrank_guilds.world", "classicrank_guilds.normalized_name"],
            ondelete="CASCADE",
            name="fk_cr_guild_roster_members_guild",
        ),
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_guild_name ~ '[^[:space:]]'", name="guild_key_nonempty"),
        CheckConstraint("normalized_name ~ '[^[:space:]]'", name="norm_name_nonempty"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint("level IS NULL OR level >= 0", name="level_nonnegative"),
        CheckConstraint("job IS NULL OR job ~ '[^[:space:]]'", name="job_nonempty"),
        CheckConstraint("role IS NULL OR role ~ '[^[:space:]]'", name="role_nonempty"),
        CheckConstraint("levels_7d IS NULL OR levels_7d >= 0", name="levels_7d_nonnegative"),
    )

    def to_member(self) -> ClassicRankGuildRosterMember:
        """Converts this ORM row into a frozen `ClassicRankGuildRosterMember` snapshot."""
        return ClassicRankGuildRosterMember(
            name=self.name,
            world=self.world,
            level=self.level,
            job=self.job,
            role=self.role,
            guild_master=self.guild_master,
            joined_at=self.joined_at,
            seen_in_game=self.seen_in_game,
            last_seen=self.last_seen,
            levels_7d=self.levels_7d,
            probably_left=self.probably_left,
        )


class ClassicRankGuildRosterSnapshotRecord(Base):
    """Immutable daily or registration baseline roster snapshot for departure diffing."""

    __tablename__ = "classicrank_guild_roster_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), nullable=False)
    normalized_guild_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        nullable=False,
    )
    snapshot_kind: Mapped[ClassicRankGuildSnapshotKind] = mapped_column(
        str_enum_column(ClassicRankGuildSnapshotKind, constraint_name="snapshot_kind"),
        nullable=False,
    )
    utc_day: Mapped[date] = mapped_column(Date, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, server_default=func.now())
    member_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    member_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )

    __table_args__ = (
        UniqueConstraint(
            "id",
            "world",
            "normalized_guild_name",
            name="uq_cr_guild_roster_snaps_id_world_guild",
        ),
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_guild_name ~ '[^[:space:]]'", name="guild_key_nonempty"),
        CheckConstraint("member_count >= 0", name="member_count_nonneg"),
        CheckConstraint(
            "member_count = coalesce(array_length(member_names, 1), 0)",
            name="member_count_matches",
        ),
        # Allow at most one shared daily snapshot per guild/day while keeping registration snapshots unlimited.
        Index(
            "uq_cr_guild_roster_snaps_daily",
            "world",
            "normalized_guild_name",
            "utc_day",
            unique=True,
            postgresql_where=text("snapshot_kind = 'daily'"),
        ),
        Index(
            "ix_cr_guild_roster_snaps_daily_lookup",
            "world",
            "normalized_guild_name",
            desc("utc_day"),
            postgresql_where=text("snapshot_kind = 'daily'"),
        ),
    )
