"""Initial PostgreSQL schema for server config, fame, parties, and timeouts.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply initial schema for revision 0001_initial_schema."""
    op.create_table(
        "server_configs",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("embed_color", sa.String(length=32), server_default=sa.text("'aqua'"), nullable=False),
        sa.Column("party_divider_role_id", sa.BigInteger(), nullable=True),
        sa.Column("fame_emoji_id", sa.Text(), nullable=True),
        sa.Column("defame_emoji_id", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", name="pk_server_configs"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_server_configs_server_id_positive")),
        sa.CheckConstraint(
            "party_divider_role_id IS NULL OR party_divider_role_id > 0",
            name=op.f("ck_server_configs_party_divider_role_id_positive"),
        ),
        sa.CheckConstraint(
            "fame_emoji_id IS NULL OR fame_emoji_id ~ '[^[:space:]]'",
            name=op.f("ck_server_configs_fame_emoji_id_nonempty"),
        ),
        sa.CheckConstraint(
            "defame_emoji_id IS NULL OR defame_emoji_id ~ '[^[:space:]]'",
            name=op.f("ck_server_configs_defame_emoji_id_nonempty"),
        ),
        sa.CheckConstraint(
            "fame_emoji_id IS NULL OR defame_emoji_id IS NULL OR "
            "replace(replace(fame_emoji_id, chr(65039), ''), chr(65038), '') <> "
            "replace(replace(defame_emoji_id, chr(65039), ''), chr(65038), '')",
            name=op.f("ck_server_configs_distinct_fame_emojis"),
        ),
        sa.CheckConstraint(
            "embed_color IN ('aqua', 'blue', 'blurple', 'gold', 'green', 'orange', 'pink', "
            "'purple', 'red', 'teal', 'yellow', 'grey', 'white', 'black')",
            name=op.f("ck_server_configs_embed_color"),
        ),
    )

    op.create_table(
        "server_config_roles",
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("role_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("role_type", sa.String(length=32), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "role_id", name="pk_server_config_roles"),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server_configs.server_id"],
            name="fk_server_config_roles_server_id_server_configs",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("role_id > 0", name=op.f("ck_server_config_roles_role_id_positive")),
        sa.CheckConstraint("role_type IN ('admin', 'blocked')", name=op.f("ck_server_config_roles_role_type")),
    )
    op.create_index(
        "ix_server_config_roles_server_type",
        "server_config_roles",
        ["server_id", "role_type"],
        unique=False,
    )

    op.create_table(
        "user_fame_totals",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("total_fame", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_famed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "user_id", name="pk_user_fame_totals"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_user_fame_totals_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_fame_totals_user_id_positive")),
    )
    op.create_index(
        "ix_user_fame_totals_server_ranking",
        "user_fame_totals",
        ["server_id", sa.literal_column("total_fame DESC"), "user_id"],
        unique=False,
    )

    op.create_table(
        "fame_transactions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("giver_id", sa.BigInteger(), nullable=False),
        sa.Column("receiver_id", sa.BigInteger(), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("transaction_type", sa.String(length=32), server_default=sa.text("'standard'"), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("timestamp", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_fame_transactions"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_fame_transactions_server_id_positive")),
        sa.CheckConstraint("giver_id > 0", name=op.f("ck_fame_transactions_giver_id_positive")),
        sa.CheckConstraint("receiver_id > 0", name=op.f("ck_fame_transactions_receiver_id_positive")),
        sa.CheckConstraint(
            "transaction_type = 'admin_override' OR giver_id <> receiver_id",
            name=op.f("ck_fame_transactions_no_self_fame_standard"),
        ),
        sa.CheckConstraint(
            "source_id IS NULL OR source_id ~ '[^[:space:]]'",
            name=op.f("ck_fame_transactions_source_id_nonempty"),
        ),
        sa.CheckConstraint(
            "idempotency_key IS NULL OR idempotency_key ~ '[^[:space:]]'",
            name=op.f("ck_fame_transactions_idempotency_key_nonempty"),
        ),
        sa.CheckConstraint(
            "transaction_type IN ('standard', 'admin_override')",
            name=op.f("ck_fame_transactions_transaction_type"),
        ),
        sa.CheckConstraint(
            "source IN ('fame_raise_command', 'fame_drop_command', 'fame_mention_command', "
            "'defame_mention_command', 'fame_set_command', 'give_fame_button', 'fame_reaction', 'defame_reaction')",
            name=op.f("ck_fame_transactions_source"),
        ),
    )
    op.create_index(
        "uq_fame_transactions_server_source_source_id_giver_receiver",
        "fame_transactions",
        ["server_id", "source", "source_id", "giver_id", "receiver_id"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "uq_fame_transactions_server_idempotency_giver_receiver",
        "fame_transactions",
        ["server_id", "idempotency_key", "giver_id", "receiver_id"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_fame_transactions_server_timestamp",
        "fame_transactions",
        ["server_id", sa.literal_column("timestamp DESC")],
        unique=False,
    )
    op.create_index(
        "ix_fame_transactions_server_type_timestamp",
        "fame_transactions",
        ["server_id", "transaction_type", sa.literal_column("timestamp DESC")],
        unique=False,
    )
    op.create_index(
        "ix_fame_transactions_server_receiver_timestamp",
        "fame_transactions",
        ["server_id", "receiver_id", sa.literal_column("timestamp DESC")],
        unique=False,
        postgresql_include=["amount"],
    )
    op.create_index(
        "ix_fame_transactions_server_giver_timestamp",
        "fame_transactions",
        ["server_id", "giver_id", sa.literal_column("timestamp DESC")],
        unique=False,
    )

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

    op.create_table(
        "parties",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("alias", sa.String(length=8, collation="C"), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("access", sa.String(length=32), server_default=sa.text("'public'"), nullable=False),
        sa.Column("description", sa.String(length=50), nullable=True),
        sa.Column("role_id", sa.BigInteger(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_parties"),
        sa.UniqueConstraint("server_id", "alias", name="uq_parties_server_id_alias"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_parties_server_id_positive")),
        sa.CheckConstraint("created_by > 0", name=op.f("ck_parties_created_by_positive")),
        sa.CheckConstraint("role_id IS NULL OR role_id > 0", name=op.f("ck_parties_role_id_positive")),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_parties_name_nonempty")),
        sa.CheckConstraint("alias ~ '^[a-z0-9_-]{1,8}$'", name=op.f("ck_parties_alias_format")),
        sa.CheckConstraint(
            "description IS NULL OR description ~ '[^[:space:]]'",
            name=op.f("ck_parties_description_nonempty"),
        ),
        sa.CheckConstraint(
            "category IN ('training', 'boss', 'quest', 'movie', 'series', 'other')",
            name=op.f("ck_parties_category"),
        ),
        sa.CheckConstraint("access IN ('public', 'private')", name=op.f("ck_parties_access")),
    )
    op.create_index(
        "uq_parties_server_role_id",
        "parties",
        ["server_id", "role_id"],
        unique=True,
        postgresql_where=sa.text("role_id IS NOT NULL"),
    )

    op.create_table(
        "party_leaders",
        sa.Column("party_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("promoted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.PrimaryKeyConstraint("party_id", "user_id", name="pk_party_leaders"),
        sa.ForeignKeyConstraint(
            ["party_id"],
            ["parties.id"],
            name="fk_party_leaders_party_id_parties",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_party_leaders_user_id_positive")),
    )
    op.create_index("ix_party_leaders_user_party", "party_leaders", ["user_id", "party_id"], unique=False)
    op.create_index(
        "ix_party_leaders_party_order",
        "party_leaders",
        ["party_id", "promoted_at", "sort_order", "user_id"],
        unique=False,
    )

    op.create_table(
        "party_members",
        sa.Column("party_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("membership_type", sa.String(length=32), server_default=sa.text("'permanent'"), nullable=False),
        sa.Column("bio", sa.String(length=50), nullable=True),
        sa.Column("joined_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("party_id", "user_id", name="pk_party_members"),
        sa.ForeignKeyConstraint(
            ["party_id"],
            ["parties.id"],
            name="fk_party_members_party_id_parties",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_party_members_user_id_positive")),
        sa.CheckConstraint("bio IS NULL OR bio ~ '[^[:space:]]'", name=op.f("ck_party_members_bio_nonempty")),
        sa.CheckConstraint(
            "(membership_type = 'permanent' AND expires_at IS NULL) OR "
            "(membership_type = 'temporary' AND expires_at IS NOT NULL AND expires_at > joined_at)",
            name=op.f("ck_party_members_membership_expiration_consistency"),
        ),
        sa.CheckConstraint(
            "membership_type IN ('permanent', 'temporary')",
            name=op.f("ck_party_members_membership_type"),
        ),
    )
    op.create_index(
        "ix_party_members_user_party",
        "party_members",
        ["user_id", "party_id"],
        unique=False,
        postgresql_include=["expires_at"],
    )
    op.create_index(
        "ix_party_members_party_joined_at",
        "party_members",
        ["party_id", "joined_at", "user_id"],
        unique=False,
    )
    op.create_index(
        "ix_party_members_expires_at",
        "party_members",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )

    op.create_table(
        "user_timeouts",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("moderator_id", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", "user_id", name="pk_user_timeouts"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_user_timeouts_server_id_positive")),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_timeouts_user_id_positive")),
        sa.CheckConstraint("moderator_id > 0", name=op.f("ck_user_timeouts_moderator_id_positive")),
        sa.CheckConstraint("user_id <> moderator_id", name=op.f("ck_user_timeouts_no_self_timeout")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_user_timeouts_expires_after_created")),
    )
    op.create_index(
        "ix_user_timeouts_server_expires_at",
        "user_timeouts",
        ["server_id", "expires_at"],
        unique=False,
    )
    op.create_index("ix_user_timeouts_expires_at", "user_timeouts", ["expires_at"], unique=False)


def downgrade() -> None:
    """Revert initial schema for revision 0001_initial_schema."""
    op.drop_index("ix_user_timeouts_expires_at", table_name="user_timeouts")
    op.drop_index("ix_user_timeouts_server_expires_at", table_name="user_timeouts")
    op.drop_table("user_timeouts")

    op.drop_index("ix_party_members_expires_at", table_name="party_members")
    op.drop_index("ix_party_members_party_joined_at", table_name="party_members")
    op.drop_index("ix_party_members_user_party", table_name="party_members")
    op.drop_table("party_members")

    op.drop_index("ix_party_leaders_party_order", table_name="party_leaders")
    op.drop_index("ix_party_leaders_user_party", table_name="party_leaders")
    op.drop_table("party_leaders")

    op.drop_index("uq_parties_server_role_id", table_name="parties")
    op.drop_table("parties")

    op.drop_index("ix_fame_card_targets_card_order", table_name="fame_card_targets")
    op.drop_table("fame_card_targets")

    op.drop_index("ix_fame_cards_expires_at", table_name="fame_cards")
    op.drop_table("fame_cards")

    op.drop_index("ix_fame_transactions_server_giver_timestamp", table_name="fame_transactions")
    op.drop_index("ix_fame_transactions_server_receiver_timestamp", table_name="fame_transactions")
    op.drop_index("ix_fame_transactions_server_type_timestamp", table_name="fame_transactions")
    op.drop_index("ix_fame_transactions_server_timestamp", table_name="fame_transactions")
    op.drop_index("uq_fame_transactions_server_idempotency_giver_receiver", table_name="fame_transactions")
    op.drop_index("uq_fame_transactions_server_source_source_id_giver_receiver", table_name="fame_transactions")
    op.drop_table("fame_transactions")

    op.drop_index("ix_user_fame_totals_server_ranking", table_name="user_fame_totals")
    op.drop_table("user_fame_totals")

    op.drop_index("ix_server_config_roles_server_type", table_name="server_config_roles")
    op.drop_table("server_config_roles")

    op.drop_table("server_configs")
