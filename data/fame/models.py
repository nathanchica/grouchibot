from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, Text, desc, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from data.common.models import Base, CreatedAtMixin, Snowflake, str_enum_column, utc_now
from data.fame.constants import FameCardAction, FameSource, FameTransactionType


class UserFameTotal(Base):
    """Running net fame total per user per server stored in `user_fame_totals`."""

    __tablename__ = "user_fame_totals"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    total_fame: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    last_famed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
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
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("giver_id > 0", name="giver_id_positive"),
        CheckConstraint("receiver_id > 0", name="receiver_id_positive"),
        CheckConstraint("transaction_type = 'admin_override' OR giver_id <> receiver_id", name="no_self_fame_standard"),
        CheckConstraint("source_id IS NULL OR btrim(source_id) <> ''", name="source_id_nonempty"),
        CheckConstraint("idempotency_key IS NULL OR btrim(idempotency_key) <> ''", name="idempotency_key_nonempty"),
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
    target_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), nullable=False)
    action: Mapped[FameCardAction] = mapped_column(
        str_enum_column(FameCardAction, constraint_name="action"),
        nullable=False,
        default=FameCardAction.RAISE,
        server_default=text(f"'{FameCardAction.RAISE.value}'"),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("actor_id > 0", name="actor_id_positive"),
        CheckConstraint(
            "array_ndims(target_ids) = 1 AND cardinality(target_ids) >= 1 AND array_position(target_ids, NULL) IS NULL",
            name="target_ids_valid",
        ),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        Index("ix_fame_cards_expires_at", "expires_at"),
    )
