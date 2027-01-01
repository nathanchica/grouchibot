"""Extend guild applications schema for waitlist status channel, role, manual waitlist, and thread auto-delete.

Revision ID: 0020_guild_apps_waitlist_v2
Revises: 0019_daily_levelup_streaks
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_guild_apps_waitlist_v2"
down_revision: str | Sequence[str] | None = "0019_daily_levelup_streaks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0020_guild_apps_waitlist_v2."""
    # Server-level waitlist status channel, board message pointer, and waitlist role.
    op.add_column("server_application_configs", sa.Column("waitlist_status_channel_id", sa.BigInteger(), nullable=True))
    op.add_column("server_application_configs", sa.Column("waitlist_status_message_id", sa.BigInteger(), nullable=True))
    op.add_column("server_application_configs", sa.Column("waitlist_role_id", sa.BigInteger(), nullable=True))

    op.create_check_constraint(
        op.f("ck_server_application_configs_waitlist_status_ch_positive"),
        "server_application_configs",
        "waitlist_status_channel_id IS NULL OR waitlist_status_channel_id > 0",
    )
    op.create_check_constraint(
        op.f("ck_server_application_configs_waitlist_status_msg_positive"),
        "server_application_configs",
        "waitlist_status_message_id IS NULL OR waitlist_status_message_id > 0",
    )
    op.create_check_constraint(
        op.f("ck_server_application_configs_waitlist_role_id_positive"),
        "server_application_configs",
        "waitlist_role_id IS NULL OR waitlist_role_id > 0",
    )
    op.create_check_constraint(
        op.f("ck_server_application_configs_channels_distinct"),
        "server_application_configs",
        "landing_channel_id IS NULL OR waitlist_status_channel_id IS NULL "
        "OR landing_channel_id != waitlist_status_channel_id",
    )
    op.create_check_constraint(
        op.f("ck_server_application_configs_waitlist_status_msg_ch_req"),
        "server_application_configs",
        "waitlist_status_message_id IS NULL OR waitlist_status_channel_id IS NOT NULL",
    )

    # Guild application waitlist redesign columns: resend flag, manual waitlist metadata, and role cleanup state.
    op.add_column(
        "guild_applications",
        sa.Column("card_resend_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "guild_applications",
        sa.Column("is_manual_waitlist", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("guild_applications", sa.Column("waitlist_added_by_user_id", sa.BigInteger(), nullable=True))
    op.add_column("guild_applications", sa.Column("waitlist_note", sa.String(length=1000), nullable=True))
    op.add_column("guild_applications", sa.Column("assigned_waitlist_role_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "guild_applications",
        sa.Column(
            "removal_waitlist_role_cleanup_pending",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column("guild_applications", sa.Column("removal_waitlist_role_id", sa.BigInteger(), nullable=True))

    # Replace the three constraints whose predicates expand for manual waitlists and waitlisted thread deletion.
    op.drop_constraint(
        op.f("ck_guild_applications_submitted_at_status"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_removal_card_cleanup_valid"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_thread_delete_after_status"),
        "guild_applications",
        type_="check",
    )

    op.create_check_constraint(
        op.f("ck_guild_applications_manual_waitlist_added_by_pair"),
        "guild_applications",
        "is_manual_waitlist = (waitlist_added_by_user_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_waitlist_added_by_positive"),
        "guild_applications",
        "waitlist_added_by_user_id IS NULL OR waitlist_added_by_user_id > 0",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_manual_waitlist_status"),
        "guild_applications",
        "NOT is_manual_waitlist OR status IN ('waitlisted', 'accepted', 'rejected', 'user_cancelled', 'guild_removed')",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_waitlist_note_valid"),
        "guild_applications",
        "waitlist_note IS NULL OR (is_manual_waitlist AND waitlist_note ~ '[^[:space:]]')",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_assigned_waitlist_role_pos"),
        "guild_applications",
        "assigned_waitlist_role_id IS NULL OR assigned_waitlist_role_id > 0",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_removal_waitlist_role_valid"),
        "guild_applications",
        "removal_waitlist_role_id IS NULL OR (removal_waitlist_role_id > 0 AND status = 'guild_removed')",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_removal_wl_role_cleanup_valid"),
        "guild_applications",
        "NOT removal_waitlist_role_cleanup_pending "
        "OR (status = 'guild_removed' AND removal_waitlist_role_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_submitted_at_status"),
        "guild_applications",
        "(status = 'draft' AND submitted_at IS NULL) "
        "OR (status IN ('open', 'waitlist_pending') AND submitted_at IS NOT NULL) "
        "OR (status = 'waitlisted' AND (submitted_at IS NOT NULL OR is_manual_waitlist)) "
        "OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_removal_card_cleanup_valid"),
        "guild_applications",
        "NOT removal_card_cleanup_pending "
        "OR (status = 'guild_removed' AND (submitted_at IS NOT NULL OR is_manual_waitlist))",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_thread_delete_after_status"),
        "guild_applications",
        "thread_delete_after IS NULL OR status IN ('accepted', 'rejected') "
        "OR (status = 'waitlisted' AND thread_id IS NOT NULL)",
    )

    # Update partial indexes for open-only keepalive, waitlisted thread auto-deletion, and role removal cleanup.
    op.drop_index("ix_guild_apps_keepalive", table_name="guild_applications")
    op.create_index(
        "ix_guild_apps_keepalive",
        "guild_applications",
        ["last_keepalive_at"],
        unique=False,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.drop_index("ix_guild_apps_thread_delete_after", table_name="guild_applications")
    op.create_index(
        "ix_guild_apps_thread_delete_after",
        "guild_applications",
        ["thread_delete_after"],
        unique=False,
        postgresql_where=sa.text(
            "status IN ('waitlisted', 'accepted', 'rejected') "
            "AND thread_id IS NOT NULL AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
        ),
    )
    op.create_index(
        "ix_guild_apps_removal_wl_role_pending",
        "guild_applications",
        ["id"],
        unique=False,
        postgresql_where=sa.text("removal_waitlist_role_cleanup_pending"),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0020_guild_apps_waitlist_v2."""
    op.drop_index("ix_guild_apps_removal_wl_role_pending", table_name="guild_applications")
    op.drop_index("ix_guild_apps_thread_delete_after", table_name="guild_applications")
    op.create_index(
        "ix_guild_apps_thread_delete_after",
        "guild_applications",
        ["thread_delete_after"],
        unique=False,
        postgresql_where=sa.text(
            "status IN ('accepted', 'rejected') AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
        ),
    )
    op.drop_index("ix_guild_apps_keepalive", table_name="guild_applications")
    op.create_index(
        "ix_guild_apps_keepalive",
        "guild_applications",
        ["last_keepalive_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('open', 'waitlisted')"),
    )

    # Drop all modified and new constraints before dropping columns referenced by them.
    op.drop_constraint(
        op.f("ck_guild_applications_thread_delete_after_status"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_removal_card_cleanup_valid"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_submitted_at_status"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_removal_wl_role_cleanup_valid"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_removal_waitlist_role_valid"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_assigned_waitlist_role_pos"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_waitlist_note_valid"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_manual_waitlist_status"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_waitlist_added_by_positive"),
        "guild_applications",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_guild_applications_manual_waitlist_added_by_pair"),
        "guild_applications",
        type_="check",
    )

    op.drop_column("guild_applications", "removal_waitlist_role_id")
    op.drop_column("guild_applications", "removal_waitlist_role_cleanup_pending")
    op.drop_column("guild_applications", "assigned_waitlist_role_id")
    op.drop_column("guild_applications", "waitlist_note")
    op.drop_column("guild_applications", "waitlist_added_by_user_id")
    op.drop_column("guild_applications", "is_manual_waitlist")
    op.drop_column("guild_applications", "card_resend_pending")

    # Restore exact revision 0018 check constraints.
    op.create_check_constraint(
        op.f("ck_guild_applications_submitted_at_status"),
        "guild_applications",
        "(status = 'draft' AND submitted_at IS NULL) "
        "OR (status IN ('open', 'waitlist_pending', 'waitlisted') AND submitted_at IS NOT NULL) "
        "OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_removal_card_cleanup_valid"),
        "guild_applications",
        "NOT removal_card_cleanup_pending OR (status = 'guild_removed' AND submitted_at IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_guild_applications_thread_delete_after_status"),
        "guild_applications",
        "thread_delete_after IS NULL OR status IN ('accepted', 'rejected')",
    )

    op.drop_constraint(
        op.f("ck_server_application_configs_waitlist_status_msg_ch_req"),
        "server_application_configs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_server_application_configs_channels_distinct"),
        "server_application_configs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_server_application_configs_waitlist_role_id_positive"),
        "server_application_configs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_server_application_configs_waitlist_status_msg_positive"),
        "server_application_configs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_server_application_configs_waitlist_status_ch_positive"),
        "server_application_configs",
        type_="check",
    )

    op.drop_column("server_application_configs", "waitlist_role_id")
    op.drop_column("server_application_configs", "waitlist_status_message_id")
    op.drop_column("server_application_configs", "waitlist_status_channel_id")
