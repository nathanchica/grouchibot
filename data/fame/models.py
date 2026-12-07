from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, Index, Text, desc, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import Base, CreatedAtMixin, Snowflake, UTCDateTime, str_enum_column, utc_now
from data.fame.constants import FameCardAction, FameSource, FameTransactionType


class UserFameTotal(Base):
    """Running net fame total per user per server stored in `user_fame_totals`."""

    __tablename__ = "user_fame_totals"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    total_fame: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    last_famed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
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
        default=utc_now,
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


class FameCard(CreatedAtMixin, Base):
    """Persisted 24-hour interactive fame card metadata stored in `fame_cards`."""

    __tablename__ = "fame_cards"

    card_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    server_id: Mapped[Snowflake]
    actor_id: Mapped[Snowflake]
    action: Mapped[FameCardAction] = mapped_column(
        str_enum_column(FameCardAction, constraint_name="action"),
        nullable=False,
        default=FameCardAction.RAISE,
        server_default=text(f"'{FameCardAction.RAISE.value}'"),
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

    targets: Mapped[list["FameCardTarget"]] = relationship(
        back_populates="card",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[FameCardTarget.sort_order, FameCardTarget.target_id]",
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("actor_id > 0", name="actor_id_positive"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        Index("ix_fame_cards_expires_at", "expires_at"),
    )

    @property
    def target_ids(self) -> list[int]:
        """Returns card target user IDs in loaded order."""
        return [target.target_id for target in self.targets]


class FameCardTarget(Base):
    """Unique ordered target user entry for a persisted fame card stored in `fame_card_targets`."""

    __tablename__ = "fame_card_targets"

    card_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("fame_cards.card_id", ondelete="CASCADE"),
        primary_key=True,
    )
    target_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    card: Mapped["FameCard"] = relationship(back_populates="targets", lazy="raise")

    __table_args__ = (
        CheckConstraint("target_id > 0", name="target_id_positive"),
        Index("ix_fame_card_targets_card_order", "card_id", "sort_order", "target_id"),
    )
