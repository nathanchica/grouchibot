from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index
from sqlalchemy.orm import Mapped, mapped_column

from data.common.models import Base, CreatedAtMixin, Snowflake


class UserTimeout(CreatedAtMixin, Base):
    """Per-server active bot command timeout stored in `user_timeouts`."""

    __tablename__ = "user_timeouts"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    moderator_id: Mapped[Snowflake]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("moderator_id > 0", name="moderator_id_positive"),
        CheckConstraint("user_id <> moderator_id", name="no_self_timeout"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        Index("ix_user_timeouts_server_expires_at", "server_id", "expires_at"),
        Index("ix_user_timeouts_expires_at", "expires_at"),
    )
