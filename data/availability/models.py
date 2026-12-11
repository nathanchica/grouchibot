from datetime import date

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.availability.constants import (
    AVAILABILITY_SLOT_MINUTES,
    DAYS_PER_WEEK,
    MAX_OVERRIDE_END_MINUTE,
    MINUTES_PER_DAY,
    AvailabilityOverrideMode,
)
from data.availability.types import (
    AvailabilityOverride,
    OverrideAvailabilityWindow,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.common.models import Base, TimestampMixin, str_enum_column


class UserAvailabilityProfile(TimestampMixin, Base):
    """Global per-user availability profile stored in `user_availability_profiles`."""

    __tablename__ = "user_availability_profiles"

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_settings.user_id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    is_paused: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    windows: Mapped[list["UserAvailabilityWindow"]] = relationship(
        back_populates="profile",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[UserAvailabilityWindow.day_of_week, UserAvailabilityWindow.start_minute, UserAvailabilityWindow.id]",
    )
    overrides: Mapped[list["UserAvailabilityOverride"]] = relationship(
        back_populates="profile",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[UserAvailabilityOverride.override_date, UserAvailabilityOverride.id]",
    )

    __table_args__ = (CheckConstraint("user_id > 0", name="user_id_positive"),)

    def to_snapshot(self) -> UserAvailabilitySnapshot:
        """Converts this profile and its loaded windows and overrides into a frozen snapshot DTO."""
        return UserAvailabilitySnapshot(
            user_id=self.user_id,
            created_at=self.created_at,
            updated_at=self.updated_at,
            weekly_windows=tuple(window.to_window() for window in self.windows),
            overrides=tuple(override.to_override() for override in self.overrides),
            is_paused=bool(self.is_paused),
        )


class UserAvailabilityWindow(Base):
    """Recurring weekly local wall-clock availability window stored in `user_availability_windows`."""

    __tablename__ = "user_availability_windows"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "user_availability_profiles.user_id",
            ondelete="CASCADE",
            name="fk_user_avail_windows_user_id_profiles",
        ),
        nullable=False,
    )
    day_of_week: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_minute: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    end_minute: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    profile: Mapped["UserAvailabilityProfile"] = relationship(back_populates="windows", lazy="raise")

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint(f"day_of_week >= 0 AND day_of_week < {DAYS_PER_WEEK}", name="day_of_week_range"),
        CheckConstraint(f"start_minute >= 0 AND start_minute < {MINUTES_PER_DAY}", name="start_minute_range"),
        CheckConstraint(f"end_minute > start_minute AND end_minute <= {MINUTES_PER_DAY}", name="end_minute_range"),
        CheckConstraint(
            f"mod(start_minute, {AVAILABILITY_SLOT_MINUTES}) = 0 AND mod(end_minute, {AVAILABILITY_SLOT_MINUTES}) = 0",
            name="slot_granularity",
        ),
        Index(
            "uq_user_avail_windows_user_day_start",
            "user_id",
            "day_of_week",
            "start_minute",
            unique=True,
            postgresql_include=["end_minute"],
        ),
    )

    @property
    def duration_minutes(self) -> int:
        """Returns the window duration in minutes."""
        return self.end_minute - self.start_minute

    def to_window(self) -> WeeklyAvailabilityWindow:
        """Converts this ORM row into a frozen `WeeklyAvailabilityWindow` DTO."""
        return WeeklyAvailabilityWindow(
            day_of_week=self.day_of_week,
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )


class UserAvailabilityOverride(Base):
    """Per-date special-hours or blackout override stored in `user_availability_overrides`."""

    __tablename__ = "user_availability_overrides"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "user_availability_profiles.user_id",
            ondelete="CASCADE",
            name="fk_user_avail_overrides_user_id_profiles",
        ),
        nullable=False,
    )
    override_date: Mapped[date] = mapped_column(Date, nullable=False)
    override_mode: Mapped[AvailabilityOverrideMode] = mapped_column(
        str_enum_column(AvailabilityOverrideMode, constraint_name="override_mode"),
        nullable=False,
    )

    profile: Mapped["UserAvailabilityProfile"] = relationship(back_populates="overrides", lazy="raise")
    windows: Mapped[list["UserAvailabilityOverrideWindow"]] = relationship(
        back_populates="override",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[UserAvailabilityOverrideWindow.start_minute, UserAvailabilityOverrideWindow.id]",
    )

    __table_args__ = (
        UniqueConstraint("user_id", "override_date", name="uq_user_avail_overrides_user_date"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_user_avail_overrides_date", "override_date"),
    )

    @property
    def is_day_off(self) -> bool:
        """Returns True when this override replaces the date with zero available windows."""
        return self.override_mode == AvailabilityOverrideMode.REPLACE and not self.windows

    def to_override(self) -> AvailabilityOverride:
        """Converts this ORM row and its loaded windows into a frozen `AvailabilityOverride` DTO."""
        return AvailabilityOverride(
            override_date=self.override_date,
            override_mode=self.override_mode,
            windows=tuple(window.to_window() for window in self.windows),
        )


class UserAvailabilityOverrideWindow(Base):
    """Special-date local wall-clock window stored in `user_availability_override_windows`."""

    __tablename__ = "user_availability_override_windows"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    override_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "user_availability_overrides.id",
            ondelete="CASCADE",
            name="fk_user_avail_override_windows_override_id",
        ),
        nullable=False,
    )
    start_minute: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    end_minute: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    override: Mapped["UserAvailabilityOverride"] = relationship(back_populates="windows", lazy="raise")

    __table_args__ = (
        CheckConstraint(f"start_minute >= 0 AND start_minute < {MINUTES_PER_DAY}", name="start_minute_range"),
        CheckConstraint(
            f"end_minute > start_minute AND end_minute <= {MAX_OVERRIDE_END_MINUTE}",
            name="end_minute_range",
        ),
        CheckConstraint(f"end_minute - start_minute <= {MINUTES_PER_DAY}", name="duration_max_day"),
        CheckConstraint(
            f"mod(start_minute, {AVAILABILITY_SLOT_MINUTES}) = 0 AND mod(end_minute, {AVAILABILITY_SLOT_MINUTES}) = 0",
            name="slot_granularity",
        ),
        Index(
            "uq_user_avail_override_windows_override_start",
            "override_id",
            "start_minute",
            unique=True,
            postgresql_include=["end_minute"],
        ),
    )

    @property
    def duration_minutes(self) -> int:
        """Returns the window duration in minutes."""
        return self.end_minute - self.start_minute

    @property
    def spills_overnight(self) -> bool:
        """Returns True when the window extends past local midnight into `override_date + 1`."""
        return self.end_minute > MINUTES_PER_DAY

    def to_window(self) -> OverrideAvailabilityWindow:
        """Converts this ORM row into a frozen `OverrideAvailabilityWindow` DTO."""
        return OverrideAvailabilityWindow(
            start_minute=self.start_minute,
            end_minute=self.end_minute,
        )
