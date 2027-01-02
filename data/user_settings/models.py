from sqlalchemy import BigInteger, CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from data.common.models import Base, TimestampMixin
from domain.user_settings.constants import USER_TIMEZONE_MAX_LENGTH, USER_TIMEZONE_PATTERN


class UserSettings(TimestampMixin, Base):
    """Global per-user preferences persisted in `user_settings`."""

    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    timezone: Mapped[str | None] = mapped_column(String(USER_TIMEZONE_MAX_LENGTH), nullable=True, default=None)

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint(f"timezone IS NULL OR timezone ~ '{USER_TIMEZONE_PATTERN}'", name="timezone_format"),
    )
