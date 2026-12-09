"""Add user_characters table.

Revision ID: 0006_user_characters
Revises: 0005_user_settings
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_user_characters"
down_revision: str | Sequence[str] | None = "0005_user_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0006_user_characters."""
    op.create_table(
        "user_characters",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=25), nullable=False),
        sa.Column("normalized_name", sa.String(length=75, collation="C"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_characters"),
        sa.UniqueConstraint("user_id", "normalized_name", name="uq_user_characters_user_id_normalized_name"),
        sa.CheckConstraint("user_id > 0", name=op.f("ck_user_characters_user_id_positive")),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_user_characters_name_nonempty")),
        sa.CheckConstraint(
            "normalized_name ~ '[^[:space:]]'",
            name=op.f("ck_user_characters_normalized_name_nonempty"),
        ),
    )
    op.create_index(
        "ix_user_characters_user_created_at",
        "user_characters",
        ["user_id", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes for revision 0006_user_characters."""
    op.drop_index("ix_user_characters_user_created_at", table_name="user_characters")
    op.drop_table("user_characters")
