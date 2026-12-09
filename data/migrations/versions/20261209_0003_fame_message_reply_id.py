"""Add nullable reply_message_id to fame_messages and retire legacy bot-reply rows.

Pre-0003 rows stored the bot's reply ID in `fame_messages.message_id` and cannot be
backfilled to the author's command message ID. Upgrading deletes those rows (cascading
to `fame_message_targets`) without affecting `fame_transactions` or `user_fame_totals`.

Revision ID: 0003_fame_message_reply_id
Revises: 0002_fame_reply_messages
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_fame_message_reply_id"
down_revision: str | Sequence[str] | None = "0002_fame_reply_messages"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0003_fame_message_reply_id and retire legacy bot-reply rows."""
    op.execute("DELETE FROM fame_messages")
    op.add_column("fame_messages", sa.Column("reply_message_id", sa.BigInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_fame_messages_reply_message_id_positive"),
        "fame_messages",
        "reply_message_id IS NULL OR reply_message_id > 0",
    )


def downgrade() -> None:
    """Revert schema changes for revision 0003_fame_message_reply_id."""
    op.drop_constraint(op.f("ck_fame_messages_reply_message_id_positive"), "fame_messages", type_="check")
    op.drop_column("fame_messages", "reply_message_id")
