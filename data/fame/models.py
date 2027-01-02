from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, Index, Text, desc, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import Base, CreatedAtMixin, OptionalSnowflake, Snowflake, UTCDateTime, str_enum_column
from domain.fame.constants import FameSource, FameTransactionType


class UserFameTotal(Base):
    """Running net fame total per user per server stored in `user_fame_totals`."""

    __tablename__ = "user_fame_totals"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    total_fame: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    last_famed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_user_fame_totals_server_ranking", "server_id", desc("total_fame"), "user_id"),
    )


class FameTransaction(Base):
    """Append-only fame audit and per-source idempotency log stored in `fame_transactions`."""

    __tablename__ = "fame_transactions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    server_id: Mapped[Snowflake]
    giver_id: Mapped[Snowflake]
    receiver_id: Mapped[Snowflake]
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    transaction_type: Mapped[FameTransactionType] = mapped_column(
        str_enum_column(FameTransactionType, constraint_name="transaction_type"),
        nullable=False,
        default=FameTransactionType.STANDARD,
        server_default=text(f"'{FameTransactionType.STANDARD.value}'"),
    )
    source: Mapped[FameSource] = mapped_column(
        str_enum_column(FameSource, constraint_name="source"),
        nullable=False,
    )
    source_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    timestamp: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("giver_id > 0", name="giver_id_positive"),
        CheckConstraint("receiver_id > 0", name="receiver_id_positive"),
        CheckConstraint("transaction_type = 'admin_override' OR giver_id <> receiver_id", name="no_self_fame_standard"),
        CheckConstraint("source_id IS NULL OR source_id ~ '[^[:space:]]'", name="source_id_nonempty"),
        CheckConstraint("idempotency_key IS NULL OR idempotency_key ~ '[^[:space:]]'", name="idempotency_key_nonempty"),
        Index(
            "uq_fame_transactions_server_source_source_id_giver_receiver",
            "server_id",
            "source",
            "source_id",
            "giver_id",
            "receiver_id",
            unique=True,
            postgresql_where=text("source_id IS NOT NULL"),
        ),
        Index(
            "uq_fame_transactions_server_idempotency_giver_receiver",
            "server_id",
            "idempotency_key",
            "giver_id",
            "receiver_id",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_fame_transactions_server_timestamp", "server_id", desc("timestamp")),
        Index("ix_fame_transactions_server_type_timestamp", "server_id", "transaction_type", desc("timestamp")),
        Index(
            "ix_fame_transactions_server_receiver_timestamp",
            "server_id",
            "receiver_id",
            desc("timestamp"),
            postgresql_include=["amount"],
        ),
        Index("ix_fame_transactions_server_giver_timestamp", "server_id", "giver_id", desc("timestamp")),
    )


class FameMessage(CreatedAtMixin, Base):
    """Persisted tracked fame message metadata stored in `fame_messages`."""

    __tablename__ = "fame_messages"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    server_id: Mapped[Snowflake]
    channel_id: Mapped[Snowflake]
    actor_id: Mapped[Snowflake]
    reply_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    reaction_emoji: Mapped[str] = mapped_column(Text, nullable=False)
    emoji_display: Mapped[str] = mapped_column(Text, nullable=False)
    join_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))

    targets: Mapped[list["FameMessageTarget"]] = relationship(
        back_populates="message",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[FameMessageTarget.sort_order, FameMessageTarget.target_id]",
    )

    __table_args__ = (
        CheckConstraint("message_id > 0", name="message_id_positive"),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("channel_id > 0", name="channel_id_positive"),
        CheckConstraint("actor_id > 0", name="actor_id_positive"),
        CheckConstraint("reply_message_id IS NULL OR reply_message_id > 0", name="reply_message_id_positive"),
        CheckConstraint("reaction_emoji ~ '[^[:space:]]'", name="reaction_emoji_nonempty"),
        CheckConstraint("emoji_display ~ '[^[:space:]]'", name="emoji_display_nonempty"),
        CheckConstraint("join_count >= 0", name="join_count_nonnegative"),
    )

    @property
    def target_ids(self) -> list[int]:
        """Returns all tracked target user IDs in loaded order."""
        return [target.target_id for target in self.targets]

    @property
    def display_target_ids(self) -> list[int]:
        """Returns initial non-actor target user IDs displayed in the reply message."""
        return [target.target_id for target in self.targets if target.target_id != self.actor_id]


class FameMessageTarget(Base):
    """Unique ordered target user entry for a tracked fame message stored in `fame_message_targets`."""

    __tablename__ = "fame_message_targets"

    message_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("fame_messages.message_id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    target_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    message: Mapped["FameMessage"] = relationship(back_populates="targets", lazy="raise")

    __table_args__ = (
        CheckConstraint("target_id > 0", name="target_id_positive"),
        Index("ix_fame_message_targets_message_order", "message_id", "sort_order", "target_id"),
    )
