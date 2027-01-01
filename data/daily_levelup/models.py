from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Identity, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import Base, CreatedAtMixin, OptionalSnowflake, TimestampMixin
from data.daily_levelup.constants import (
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
    DEFAULT_DAILY_LEVELUP_SHOW_STREAKS,
)


class ServerDailyLevelupConfig(TimestampMixin, Base):
    """Per-server daily level-up configuration isolated from `server_configs`."""

    __tablename__ = "server_daily_levelup_configs"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    message: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    show_streaks: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=DEFAULT_DAILY_LEVELUP_SHOW_STREAKS,
        server_default=text("true"),
    )

    roles: Mapped[list["ServerDailyLevelupRole"]] = relationship(
        back_populates="daily_levelup_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by=(
            "[ServerDailyLevelupRole.created_at, ServerDailyLevelupRole.sort_order, ServerDailyLevelupRole.role_id]"
        ),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("channel_id IS NULL OR channel_id > 0", name="channel_id_positive"),
        CheckConstraint(
            "message IS NULL OR "
            f"(message ~ '[^[:space:]]' AND char_length(message) <= {DAILY_LEVELUP_MESSAGE_MAX_LENGTH})",
            name="message_valid",
        ),
    )

    @property
    def allowed_role_ids(self) -> list[int]:
        """Returns configured allowed role IDs in loaded order."""
        return [role.role_id for role in self.roles]


class ServerDailyLevelupRole(CreatedAtMixin, Base):
    """Allowlisted Discord role for daily level-up announcements."""

    __tablename__ = "server_daily_levelup_roles"

    server_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_daily_levelup_configs.server_id",
            ondelete="CASCADE",
            name="fk_server_daily_levelup_roles_server_id",
        ),
        primary_key=True,
    )
    role_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    daily_levelup_config: Mapped["ServerDailyLevelupConfig"] = relationship(
        back_populates="roles",
        lazy="raise",
    )

    __table_args__ = (
        CheckConstraint("role_id > 0", name="role_id_positive"),
        Index("ix_server_daily_levelup_roles_server_order", "server_id", "sort_order", "role_id"),
    )
