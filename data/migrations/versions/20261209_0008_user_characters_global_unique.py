"""Enforce global uniqueness on user_characters.normalized_name.

Revision ID: 0008_user_characters_global_unique
Revises: 0007_classicrank_characters
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008_user_characters_global_unique"
down_revision: str | Sequence[str] | None = "0007_classicrank_characters"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Deduplicate user_characters by normalized_name and enforce global uniqueness."""
    op.execute(
        "DELETE FROM user_characters WHERE id IN ("
        "SELECT id FROM ("
        "SELECT id, ROW_NUMBER() OVER (PARTITION BY normalized_name ORDER BY created_at ASC, id ASC) AS row_num "
        "FROM user_characters"
        ") AS ranked WHERE row_num > 1)"
    )
    op.drop_constraint("uq_user_characters_user_id_normalized_name", "user_characters", type_="unique")
    op.create_unique_constraint("uq_user_characters_normalized_name", "user_characters", ["normalized_name"])


def downgrade() -> None:
    """Revert user_characters global uniqueness back to per-user uniqueness."""
    op.drop_constraint("uq_user_characters_normalized_name", "user_characters", type_="unique")
    op.create_unique_constraint(
        "uq_user_characters_user_id_normalized_name",
        "user_characters",
        ["user_id", "normalized_name"],
    )
