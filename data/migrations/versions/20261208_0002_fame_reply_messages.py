"""Replace fame_cards with fame_messages and add fame_reply_reaction source.

Revision ID: 0002_fame_reply_messages
Revises: 0001_initial_schema
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_fame_reply_messages"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0002_fame_reply_messages."""
    op.drop_index("ix_fame_card_targets_card_order", table_name="fame_card_targets")
    op.drop_table("fame_card_targets")

    op.drop_index("ix_fame_cards_expires_at", table_name="fame_cards")
    op.drop_table("fame_cards")

    op.drop_constraint(op.f("ck_fame_transactions_source"), "fame_transactions", type_="check")
    op.create_check_constraint(
        op.f("ck_fame_transactions_source"),
        "fame_transactions",
        "source IN ('fame_raise_command', 'fame_drop_command', 'fame_mention_command', "
        "'defame_mention_command', 'fame_set_command', 'give_fame_button', "
        "'fame_reply_reaction', 'fame_reaction', 'defame_reaction')",
    )

    op.create_table(
        "fame_messages",
        sa.Column("message_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("reaction_emoji", sa.Text(), nullable=False),
        sa.Column("emoji_display", sa.Text(), nullable=False),
        sa.Column("join_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("message_id", name="pk_fame_messages"),
        sa.CheckConstraint("message_id > 0", name=op.f("ck_fame_messages_message_id_positive")),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_fame_messages_server_id_positive")),
        sa.CheckConstraint("channel_id > 0", name=op.f("ck_fame_messages_channel_id_positive")),
        sa.CheckConstraint("actor_id > 0", name=op.f("ck_fame_messages_actor_id_positive")),
        sa.CheckConstraint(
            "reaction_emoji ~ '[^[:space:]]'",
            name=op.f("ck_fame_messages_reaction_emoji_nonempty"),
        ),
        sa.CheckConstraint(
            "emoji_display ~ '[^[:space:]]'",
            name=op.f("ck_fame_messages_emoji_display_nonempty"),
        ),
        sa.CheckConstraint("join_count >= 0", name=op.f("ck_fame_messages_join_count_nonnegative")),
    )

    op.create_table(
        "fame_message_targets",
        sa.Column("message_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("target_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("message_id", "target_id", name="pk_fame_message_targets"),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["fame_messages.message_id"],
            name="fk_fame_message_targets_message_id_fame_messages",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("target_id > 0", name=op.f("ck_fame_message_targets_target_id_positive")),
    )
    op.create_index(
        "ix_fame_message_targets_message_order",
        "fame_message_targets",
        ["message_id", "sort_order", "target_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes for revision 0002_fame_reply_messages."""
    op.drop_index("ix_fame_message_targets_message_order", table_name="fame_message_targets")
    op.drop_table("fame_message_targets")
    op.drop_table("fame_messages")

    # Keep ck_fame_transactions_source accepting 'fame_reply_reaction' so append-only audit rows
    # written after upgrading remain valid and do not block PostgreSQL check-constraint validation.
    op.create_table(
        "fame_cards",
        sa.Column("card_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(length=32), server_default=sa.text("'raise'"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("card_id", name="pk_fame_cards"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_fame_cards_server_id_positive")),
        sa.CheckConstraint("actor_id > 0", name=op.f("ck_fame_cards_actor_id_positive")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_fame_cards_expires_after_created")),
        sa.CheckConstraint("action IN ('raise')", name=op.f("ck_fame_cards_action")),
    )
    op.create_index("ix_fame_cards_expires_at", "fame_cards", ["expires_at"], unique=False)

    op.create_table(
        "fame_card_targets",
        sa.Column("card_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("card_id", "target_id", name="pk_fame_card_targets"),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["fame_cards.card_id"],
            name="fk_fame_card_targets_card_id_fame_cards",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("target_id > 0", name=op.f("ck_fame_card_targets_target_id_positive")),
    )
    op.create_index(
        "ix_fame_card_targets_card_order",
        "fame_card_targets",
        ["card_id", "sort_order", "target_id"],
        unique=False,
    )
