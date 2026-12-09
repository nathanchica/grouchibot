from sqlalchemy import BigInteger, CheckConstraint, Identity, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from data.common.models import Base, CreatedAtMixin, Snowflake
from data.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
)


class UserCharacter(CreatedAtMixin, Base):
    """Global per-user game character record persisted in `user_characters`."""

    __tablename__ = "user_characters"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[Snowflake]
    name: Mapped[str] = mapped_column(String(USER_CHARACTER_NAME_MAX_LENGTH), nullable=False)
    normalized_name: Mapped[str] = mapped_column(
        String(USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("user_id", "normalized_name", name="uq_user_characters_user_id_normalized_name"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint("normalized_name ~ '[^[:space:]]'", name="normalized_name_nonempty"),
        Index("ix_user_characters_user_created_at", "user_id", "created_at", "id"),
    )
