"""Add classicrank_characters table.

Revision ID: 0007_classicrank_characters
Revises: 0006_user_characters
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_classicrank_characters"
down_revision: str | Sequence[str] | None = "0006_user_characters"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0007_classicrank_characters."""
    op.create_table(
        "classicrank_characters",
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_name", sa.String(length=75, collation="C"), nullable=False),
        sa.Column("name", sa.String(length=25), nullable=False),
        sa.Column("display_name", sa.String(length=25), nullable=False),
        sa.Column("level", sa.BigInteger(), nullable=False),
        sa.Column("job", sa.String(length=64), nullable=True),
        sa.Column("job_tier", sa.BigInteger(), nullable=True),
        sa.Column("job_tier_label", sa.String(length=64), nullable=True),
        sa.Column("family", sa.String(length=64), nullable=True),
        sa.Column("fame", sa.BigInteger(), nullable=False),
        sa.Column("overall_rank", sa.BigInteger(), nullable=True),
        sa.Column("job_rank", sa.BigInteger(), nullable=True),
        sa.Column("fame_rank", sa.BigInteger(), nullable=True),
        sa.Column("photo_url", sa.Text(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=True),
        sa.Column("last_checked", sa.DateTime(timezone=True), nullable=True),
        sa.Column("level_updated", sa.DateTime(timezone=True), nullable=True),
        sa.Column("profile_url", sa.Text(), nullable=True),
        sa.Column("source_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("world", "normalized_name", name="pk_classicrank_characters"),
        sa.CheckConstraint("world ~ '^[a-z0-9_-]+$'", name=op.f("ck_classicrank_characters_world_format")),
        sa.CheckConstraint(
            "normalized_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_normalized_name_nonempty"),
        ),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name=op.f("ck_classicrank_characters_name_nonempty")),
        sa.CheckConstraint(
            "display_name ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_display_name_nonempty"),
        ),
        sa.CheckConstraint("level >= 0", name=op.f("ck_classicrank_characters_level_nonnegative")),
        sa.CheckConstraint(
            "job IS NULL OR job ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_job_nonempty"),
        ),
        sa.CheckConstraint(
            "job_tier IS NULL OR job_tier >= 0",
            name=op.f("ck_classicrank_characters_job_tier_nonnegative"),
        ),
        sa.CheckConstraint(
            "job_tier_label IS NULL OR job_tier_label ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_job_tier_label_nonempty"),
        ),
        sa.CheckConstraint(
            "family IS NULL OR family ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_family_nonempty"),
        ),
        sa.CheckConstraint(
            "overall_rank IS NULL OR overall_rank > 0",
            name=op.f("ck_classicrank_characters_overall_rank_positive"),
        ),
        sa.CheckConstraint(
            "job_rank IS NULL OR job_rank > 0",
            name=op.f("ck_classicrank_characters_job_rank_positive"),
        ),
        sa.CheckConstraint(
            "fame_rank IS NULL OR fame_rank > 0",
            name=op.f("ck_classicrank_characters_fame_rank_positive"),
        ),
        sa.CheckConstraint(
            "photo_url IS NULL OR photo_url ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_photo_url_nonempty"),
        ),
        sa.CheckConstraint(
            "profile_url IS NULL OR profile_url ~ '[^[:space:]]'",
            name=op.f("ck_classicrank_characters_profile_url_nonempty"),
        ),
    )
    op.create_index(
        "ix_classicrank_characters_world_fetched_at",
        "classicrank_characters",
        ["world", "fetched_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes for revision 0007_classicrank_characters."""
    op.drop_index("ix_classicrank_characters_world_fetched_at", table_name="classicrank_characters")
    op.drop_table("classicrank_characters")
