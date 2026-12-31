"""Add guild applications config and application lifecycle tables.

Revision ID: 0018_guild_applications
Revises: 0017_rotation_v2_cutover
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018_guild_applications"
down_revision: str | Sequence[str] | None = "0017_rotation_v2_cutover"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes for revision 0018_guild_applications."""
    # Dedicated per-server config table stays isolated from server_configs resets.
    op.create_table(
        "server_application_configs",
        sa.Column("server_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("landing_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("server_id", name="pk_server_application_configs"),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_server_application_configs_server_id_positive")),
        sa.CheckConstraint(
            "landing_channel_id IS NULL OR landing_channel_id > 0",
            name=op.f("ck_server_application_configs_landing_channel_id_positive"),
        ),
    )

    op.create_table(
        "server_application_guilds",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_guild_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("guild_name", sa.String(length=64), nullable=False),
        sa.Column("sort_order", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_paused", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=True),
        sa.Column("questions_revision", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("open_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("waitlist_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("archive_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("threads_parent_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("welcome_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("show_waitlist_position", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("require_timezone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("require_character", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("min_character_level", sa.Integer(), nullable=True),
        sa.Column("require_preferred_name", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("welcome_message", sa.String(length=1000), nullable=True),
        sa.Column("rejection_message", sa.String(length=1000), nullable=True),
        sa.Column("launcher_message_id", sa.BigInteger(), nullable=True),
        sa.Column("dashboard_message_id", sa.BigInteger(), nullable=True),
        sa.Column("waitlist_index_message_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_server_application_guilds"),
        sa.ForeignKeyConstraint(
            ["server_id"],
            ["server_application_configs.server_id"],
            name="fk_app_guilds_server_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["world", "normalized_guild_name"],
            ["classicrank_guilds.world", "classicrank_guilds.normalized_name"],
            name="fk_app_guilds_classicrank_guild",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "server_id",
            "world",
            "normalized_guild_name",
            name="uq_app_guilds_server_world_key",
        ),
        sa.CheckConstraint("world ~ '^[a-z0-9_-]+$'", name=op.f("ck_server_application_guilds_world_format")),
        sa.CheckConstraint(
            "normalized_guild_name ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guilds_guild_key_nonempty"),
        ),
        sa.CheckConstraint(
            "guild_name ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guilds_guild_name_nonempty"),
        ),
        sa.CheckConstraint("sort_order >= 0", name=op.f("ck_server_application_guilds_sort_order_nonnegative")),
        sa.CheckConstraint(
            "description IS NULL OR description ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guilds_description_nonempty"),
        ),
        sa.CheckConstraint(
            "questions_revision >= 0",
            name=op.f("ck_server_application_guilds_questions_rev_nonnegative"),
        ),
        sa.CheckConstraint(
            "open_channel_id IS NULL OR open_channel_id > 0",
            name=op.f("ck_server_application_guilds_open_channel_positive"),
        ),
        sa.CheckConstraint(
            "waitlist_channel_id IS NULL OR waitlist_channel_id > 0",
            name=op.f("ck_server_application_guilds_waitlist_channel_positive"),
        ),
        sa.CheckConstraint(
            "archive_channel_id IS NULL OR archive_channel_id > 0",
            name=op.f("ck_server_application_guilds_archive_channel_positive"),
        ),
        sa.CheckConstraint(
            "threads_parent_channel_id IS NULL OR threads_parent_channel_id > 0",
            name=op.f("ck_server_application_guilds_threads_parent_positive"),
        ),
        sa.CheckConstraint(
            "welcome_channel_id IS NULL OR welcome_channel_id > 0",
            name=op.f("ck_server_application_guilds_welcome_channel_positive"),
        ),
        sa.CheckConstraint(
            "launcher_message_id IS NULL OR launcher_message_id > 0",
            name=op.f("ck_server_application_guilds_launcher_msg_positive"),
        ),
        sa.CheckConstraint(
            "dashboard_message_id IS NULL OR dashboard_message_id > 0",
            name=op.f("ck_server_application_guilds_dashboard_msg_positive"),
        ),
        sa.CheckConstraint(
            "waitlist_index_message_id IS NULL OR waitlist_index_message_id > 0",
            name=op.f("ck_server_application_guilds_waitlist_index_msg_positive"),
        ),
        sa.CheckConstraint(
            "(open_channel_id IS NULL OR waitlist_channel_id IS NULL OR open_channel_id != waitlist_channel_id) "
            "AND (open_channel_id IS NULL OR archive_channel_id IS NULL OR open_channel_id != archive_channel_id) "
            "AND (open_channel_id IS NULL OR threads_parent_channel_id IS NULL "
            "OR open_channel_id != threads_parent_channel_id) "
            "AND (waitlist_channel_id IS NULL OR archive_channel_id IS NULL "
            "OR waitlist_channel_id != archive_channel_id) "
            "AND (waitlist_channel_id IS NULL OR threads_parent_channel_id IS NULL "
            "OR waitlist_channel_id != threads_parent_channel_id) "
            "AND (archive_channel_id IS NULL OR threads_parent_channel_id IS NULL "
            "OR archive_channel_id != threads_parent_channel_id)",
            name=op.f("ck_server_application_guilds_channels_distinct"),
        ),
        sa.CheckConstraint(
            "min_character_level IS NULL OR (require_character AND min_character_level > 0)",
            name=op.f("ck_server_application_guilds_min_char_level_valid"),
        ),
        sa.CheckConstraint(
            "welcome_message IS NULL OR welcome_message ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guilds_welcome_msg_nonempty"),
        ),
        sa.CheckConstraint(
            "rejection_message IS NULL OR rejection_message ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guilds_rejection_msg_nonempty"),
        ),
    )
    op.create_index(
        "uq_app_guilds_server_open_channel",
        "server_application_guilds",
        ["server_id", "open_channel_id"],
        unique=True,
        postgresql_where=sa.text("open_channel_id IS NOT NULL"),
    )
    op.create_index(
        "uq_app_guilds_server_waitlist_channel",
        "server_application_guilds",
        ["server_id", "waitlist_channel_id"],
        unique=True,
        postgresql_where=sa.text("waitlist_channel_id IS NOT NULL"),
    )
    op.create_index(
        "uq_app_guilds_server_threads_parent",
        "server_application_guilds",
        ["server_id", "threads_parent_channel_id"],
        unique=True,
        postgresql_where=sa.text("threads_parent_channel_id IS NOT NULL"),
    )
    op.create_index(
        "ix_app_guilds_server_order",
        "server_application_guilds",
        ["server_id", "sort_order", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_app_guilds_world_key",
        "server_application_guilds",
        ["world", "normalized_guild_name"],
        unique=False,
    )

    op.create_table(
        "server_application_guild_roles",
        sa.Column("guild_config_id", sa.BigInteger(), nullable=False),
        sa.Column("action_kind", sa.String(length=32), nullable=False),
        sa.Column("role_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("sort_order", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint(
            "guild_config_id",
            "action_kind",
            "role_id",
            name="pk_server_application_guild_roles",
        ),
        sa.ForeignKeyConstraint(
            ["guild_config_id"],
            ["server_application_guilds.id"],
            name="fk_app_guild_roles_guild_id",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "action_kind IN ('accept_add', 'accept_remove', 'reject_add', 'reject_remove')",
            name=op.f("ck_server_application_guild_roles_action_kind"),
        ),
        sa.CheckConstraint(
            "role_id > 0",
            name=op.f("ck_server_application_guild_roles_role_id_positive"),
        ),
    )
    op.create_index(
        "uq_app_guild_roles_accept_role",
        "server_application_guild_roles",
        ["guild_config_id", "role_id"],
        unique=True,
        postgresql_where=sa.text("action_kind IN ('accept_add', 'accept_remove')"),
    )
    op.create_index(
        "uq_app_guild_roles_reject_role",
        "server_application_guild_roles",
        ["guild_config_id", "role_id"],
        unique=True,
        postgresql_where=sa.text("action_kind IN ('reject_add', 'reject_remove')"),
    )
    op.create_index(
        "ix_app_guild_roles_guild_order",
        "server_application_guild_roles",
        ["guild_config_id", "action_kind", "sort_order", "role_id"],
        unique=False,
    )

    op.create_table(
        "server_application_guild_questions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("guild_config_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("prompt", sa.String(length=500), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_server_application_guild_questions"),
        sa.ForeignKeyConstraint(
            ["guild_config_id"],
            ["server_application_guilds.id"],
            name="fk_app_guild_questions_guild_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "guild_config_id",
            "position",
            name="uq_app_guild_questions_guild_pos",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint(
            "position BETWEEN 1 AND 50",
            name=op.f("ck_server_application_guild_questions_position_range"),
        ),
        sa.CheckConstraint(
            "prompt ~ '[^[:space:]]'",
            name=op.f("ck_server_application_guild_questions_prompt_nonempty"),
        ),
    )

    op.create_table(
        "guild_applications",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("guild_config_id", sa.BigInteger(), nullable=True),
        sa.Column("server_id", sa.BigInteger(), nullable=False),
        sa.Column("world", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("normalized_guild_name", sa.String(length=192, collation="C"), nullable=False),
        sa.Column("guild_name_snapshot", sa.String(length=64), nullable=False),
        sa.Column("applicant_user_id", sa.BigInteger(), nullable=False),
        sa.Column("applicant_username_snapshot", sa.String(length=100), nullable=True),
        sa.Column("applicant_display_name_snapshot", sa.String(length=100), nullable=True),
        sa.Column("transcript_filename", sa.String(length=100), nullable=True),
        sa.Column("status", sa.String(length=32), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("draft_step", sa.String(length=32), nullable=True),
        sa.Column("req_timezone_snapshot", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("req_character_snapshot", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("min_character_level_snapshot", sa.Integer(), nullable=True),
        sa.Column("req_preferred_name_snapshot", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("timezone_confirmed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("character_confirmed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("preferred_name_confirmed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("prereqs_launcher_message_id", sa.BigInteger(), nullable=True),
        sa.Column("questions_revision_snapshot", sa.BigInteger(), nullable=True),
        sa.Column("questions_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("questions_message_id", sa.BigInteger(), nullable=True),
        sa.Column("edit_prompt_message_id", sa.BigInteger(), nullable=True),
        sa.Column("thread_id", sa.BigInteger(), nullable=True),
        sa.Column("thread_status_message_id", sa.BigInteger(), nullable=True),
        sa.Column("waitlist_prompt_message_id", sa.BigInteger(), nullable=True),
        sa.Column("card_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("card_message_id", sa.BigInteger(), nullable=True),
        sa.Column("card_revision", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("waitlist_position", sa.SmallInteger(), nullable=True),
        sa.Column("waitlist_offered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("waitlist_reminder_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_keepalive_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("timezone_snapshot", sa.String(length=64), nullable=True),
        sa.Column("character_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("preferred_name_snapshot", sa.String(length=17), nullable=True),
        sa.Column("questions_answers_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answers_edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_user_id", sa.BigInteger(), nullable=True),
        sa.Column("resolution_reason", sa.String(length=32), nullable=True),
        sa.Column("admin_note", sa.String(length=1000), nullable=True),
        sa.Column("rejection_message_override", sa.String(length=1000), nullable=True),
        sa.Column("is_bypassed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("removal_card_cleanup_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("removal_thread_cleanup_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("removal_archive_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("thread_delete_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("thread_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_guild_applications"),
        sa.ForeignKeyConstraint(
            ["guild_config_id"],
            ["server_application_guilds.id"],
            name="fk_guild_applications_guild_config_id",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "server_id",
            "world",
            "normalized_guild_name",
            "waitlist_position",
            name="uq_guild_apps_waitlist_pos",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint("server_id > 0", name=op.f("ck_guild_applications_server_id_positive")),
        sa.CheckConstraint("world ~ '^[a-z0-9_-]+$'", name=op.f("ck_guild_applications_world_format")),
        sa.CheckConstraint(
            "normalized_guild_name ~ '[^[:space:]]'",
            name=op.f("ck_guild_applications_guild_key_nonempty"),
        ),
        sa.CheckConstraint(
            "guild_name_snapshot ~ '[^[:space:]]'",
            name=op.f("ck_guild_applications_guild_name_snapshot_nonempty"),
        ),
        sa.CheckConstraint("applicant_user_id > 0", name=op.f("ck_guild_applications_applicant_user_id_positive")),
        sa.CheckConstraint(
            "applicant_username_snapshot IS NULL OR applicant_username_snapshot ~ '[^[:space:]]'",
            name=op.f("ck_guild_applications_applicant_username_nonempty"),
        ),
        sa.CheckConstraint(
            "applicant_display_name_snapshot IS NULL OR applicant_display_name_snapshot ~ '[^[:space:]]'",
            name=op.f("ck_guild_applications_applicant_display_name_nonempty"),
        ),
        sa.CheckConstraint(
            "transcript_filename IS NULL OR transcript_filename ~ '^[A-Za-z0-9._-]+$'",
            name=op.f("ck_guild_applications_transcript_filename_format"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'open', 'waitlist_pending', 'waitlisted', "
            "'accepted', 'rejected', 'user_cancelled', 'guild_removed')",
            name=op.f("ck_guild_applications_status"),
        ),
        sa.CheckConstraint(
            "draft_step IN ('awaiting_prereqs', 'awaiting_answers')",
            name=op.f("ck_guild_applications_draft_step"),
        ),
        sa.CheckConstraint(
            "status = 'draft' OR draft_step IS NULL",
            name=op.f("ck_guild_applications_draft_step_status"),
        ),
        sa.CheckConstraint(
            "min_character_level_snapshot IS NULL OR (req_character_snapshot AND min_character_level_snapshot > 0)",
            name=op.f("ck_guild_applications_min_char_level_snapshot_valid"),
        ),
        sa.CheckConstraint(
            "prereqs_launcher_message_id IS NULL OR prereqs_launcher_message_id > 0",
            name=op.f("ck_guild_applications_prereqs_launcher_msg_positive"),
        ),
        sa.CheckConstraint(
            "questions_message_id IS NULL OR questions_message_id > 0",
            name=op.f("ck_guild_applications_questions_msg_positive"),
        ),
        sa.CheckConstraint(
            "edit_prompt_message_id IS NULL OR edit_prompt_message_id > 0",
            name=op.f("ck_guild_applications_edit_prompt_msg_positive"),
        ),
        sa.CheckConstraint("thread_id IS NULL OR thread_id > 0", name=op.f("ck_guild_applications_thread_id_positive")),
        sa.CheckConstraint(
            "thread_status_message_id IS NULL OR thread_status_message_id > 0",
            name=op.f("ck_guild_applications_thread_status_msg_positive"),
        ),
        sa.CheckConstraint(
            "waitlist_prompt_message_id IS NULL OR waitlist_prompt_message_id > 0",
            name=op.f("ck_guild_applications_waitlist_prompt_msg_positive"),
        ),
        sa.CheckConstraint(
            "card_channel_id IS NULL OR card_channel_id > 0",
            name=op.f("ck_guild_applications_card_channel_id_positive"),
        ),
        sa.CheckConstraint(
            "card_message_id IS NULL OR card_message_id > 0",
            name=op.f("ck_guild_applications_card_message_id_positive"),
        ),
        sa.CheckConstraint(
            "removal_archive_channel_id IS NULL OR (removal_archive_channel_id > 0 AND status = 'guild_removed')",
            name=op.f("ck_guild_applications_removal_archive_ch_positive"),
        ),
        sa.CheckConstraint(
            "(card_channel_id IS NULL) = (card_message_id IS NULL)",
            name=op.f("ck_guild_applications_card_pointer_pair"),
        ),
        sa.CheckConstraint("card_revision >= 0", name=op.f("ck_guild_applications_card_revision_nonnegative")),
        sa.CheckConstraint(
            "questions_revision_snapshot IS NULL OR questions_revision_snapshot >= 0",
            name=op.f("ck_guild_applications_questions_rev_snapshot_nonneg"),
        ),
        sa.CheckConstraint(
            "questions_snapshot IS NULL OR jsonb_typeof(questions_snapshot) = 'array'",
            name=op.f("ck_guild_applications_questions_snapshot_array"),
        ),
        sa.CheckConstraint(
            "(status IN ('waitlist_pending', 'waitlisted') AND waitlist_position IS NOT NULL "
            "AND waitlist_position BETWEEN 1 AND 100) "
            "OR (status NOT IN ('waitlist_pending', 'waitlisted') AND waitlist_position IS NULL)",
            name=op.f("ck_guild_applications_waitlist_position_status"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('waitlist_pending', 'waitlisted') OR waitlist_offered_at IS NOT NULL",
            name=op.f("ck_guild_applications_waitlist_pending_offered_at"),
        ),
        sa.CheckConstraint(
            "waitlist_reminder_sent_at IS NULL OR waitlist_offered_at IS NOT NULL",
            name=op.f("ck_guild_applications_waitlist_reminder_requires_offer"),
        ),
        sa.CheckConstraint(
            "timezone_snapshot IS NULL OR timezone_snapshot ~ '^[A-Za-z0-9_+/-]+$'",
            name=op.f("ck_guild_applications_timezone_snapshot_format"),
        ),
        sa.CheckConstraint(
            "character_snapshot IS NULL OR jsonb_typeof(character_snapshot) = 'object'",
            name=op.f("ck_guild_applications_character_snapshot_object"),
        ),
        sa.CheckConstraint(
            "preferred_name_snapshot IS NULL OR preferred_name_snapshot ~ '[^[:space:]]'",
            name=op.f("ck_guild_applications_preferred_name_nonempty"),
        ),
        sa.CheckConstraint(
            "questions_answers_snapshot IS NULL OR jsonb_typeof(questions_answers_snapshot) = 'array'",
            name=op.f("ck_guild_applications_qa_snapshot_array"),
        ),
        sa.CheckConstraint(
            "(status = 'draft' AND submitted_at IS NULL) "
            "OR (status IN ('open', 'waitlist_pending', 'waitlisted') AND submitted_at IS NOT NULL) "
            "OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
            name=op.f("ck_guild_applications_submitted_at_status"),
        ),
        sa.CheckConstraint(
            "answers_edited_at IS NULL OR submitted_at IS NOT NULL",
            name=op.f("ck_guild_applications_answers_edited_requires_submit"),
        ),
        sa.CheckConstraint(
            "(status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed') AND resolved_at IS NOT NULL) "
            "OR (status NOT IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed') AND resolved_at IS NULL)",
            name=op.f("ck_guild_applications_resolved_at_status"),
        ),
        sa.CheckConstraint(
            "resolved_by_user_id IS NULL OR (resolved_by_user_id > 0 "
            "AND status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed'))",
            name=op.f("ck_guild_applications_resolved_by_user_valid"),
        ),
        sa.CheckConstraint(
            "resolution_reason IN ('applicant_cancelled', 'declined_waitlist', 'waitlist_timeout', "
            "'left_server', 'draft_timeout', 'thread_deleted', 'guild_removed', 'bypassed')",
            name=op.f("ck_guild_applications_resolution_reason"),
        ),
        sa.CheckConstraint(
            "resolution_reason IS NULL OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
            name=op.f("ck_guild_applications_resolution_reason_terminal"),
        ),
        sa.CheckConstraint(
            "(status = 'rejected' AND admin_note IS NOT NULL AND admin_note ~ '[^[:space:]]') "
            "OR (status = 'accepted' AND (admin_note IS NULL OR admin_note ~ '[^[:space:]]')) "
            "OR (status NOT IN ('accepted', 'rejected') AND admin_note IS NULL)",
            name=op.f("ck_guild_applications_admin_note_valid"),
        ),
        sa.CheckConstraint(
            "rejection_message_override IS NULL "
            "OR (status = 'rejected' AND rejection_message_override ~ '[^[:space:]]')",
            name=op.f("ck_guild_applications_rejection_override_valid"),
        ),
        sa.CheckConstraint(
            "NOT is_bypassed OR status = 'accepted'",
            name=op.f("ck_guild_applications_bypassed_requires_accepted"),
        ),
        sa.CheckConstraint(
            "NOT removal_card_cleanup_pending OR (status = 'guild_removed' AND submitted_at IS NOT NULL)",
            name=op.f("ck_guild_applications_removal_card_cleanup_valid"),
        ),
        sa.CheckConstraint(
            "NOT removal_thread_cleanup_pending OR (status = 'guild_removed' AND thread_id IS NOT NULL)",
            name=op.f("ck_guild_applications_removal_thread_cleanup_valid"),
        ),
        sa.CheckConstraint(
            "guild_config_id IS NOT NULL OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
            name=op.f("ck_guild_applications_active_requires_guild_config"),
        ),
        sa.CheckConstraint(
            "thread_delete_after IS NULL OR status IN ('accepted', 'rejected')",
            name=op.f("ck_guild_applications_thread_delete_after_status"),
        ),
        sa.CheckConstraint(
            "thread_deleted_at IS NULL OR status IN ('accepted', 'rejected', 'user_cancelled', 'guild_removed')",
            name=op.f("ck_guild_applications_thread_deleted_at_terminal"),
        ),
    )
    op.create_index(
        "uq_guild_apps_active_applicant",
        "guild_applications",
        ["server_id", "world", "normalized_guild_name", "applicant_user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('draft', 'open', 'waitlist_pending', 'waitlisted')"),
    )
    op.create_index(
        "uq_guild_apps_thread_id",
        "guild_applications",
        ["thread_id"],
        unique=True,
        postgresql_where=sa.text("thread_id IS NOT NULL"),
    )
    op.create_index(
        "ix_guild_apps_guild_status",
        "guild_applications",
        ["server_id", "world", "normalized_guild_name", "status"],
        unique=False,
    )
    op.create_index(
        "ix_guild_apps_server_applicant_status",
        "guild_applications",
        ["server_id", "applicant_user_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_guild_apps_guild_config_id",
        "guild_applications",
        ["guild_config_id"],
        unique=False,
        postgresql_where=sa.text("guild_config_id IS NOT NULL"),
    )
    op.create_index(
        "ix_guild_apps_draft_activity",
        "guild_applications",
        ["last_activity_at"],
        unique=False,
        postgresql_where=sa.text("status = 'draft'"),
    )
    op.create_index(
        "ix_guild_apps_waitlist_pending_offered",
        "guild_applications",
        ["waitlist_offered_at"],
        unique=False,
        postgresql_where=sa.text("status = 'waitlist_pending'"),
    )
    op.create_index(
        "ix_guild_apps_keepalive",
        "guild_applications",
        ["last_keepalive_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('open', 'waitlisted')"),
    )
    op.create_index(
        "ix_guild_apps_thread_delete_after",
        "guild_applications",
        ["thread_delete_after"],
        unique=False,
        postgresql_where=sa.text(
            "status IN ('accepted', 'rejected') AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
        ),
    )
    op.create_index(
        "ix_guild_apps_removal_card_pending",
        "guild_applications",
        ["id"],
        unique=False,
        postgresql_where=sa.text("removal_card_cleanup_pending"),
    )
    op.create_index(
        "ix_guild_apps_removal_thread_pending",
        "guild_applications",
        ["id"],
        unique=False,
        postgresql_where=sa.text("removal_thread_cleanup_pending"),
    )


def downgrade() -> None:
    """Revert schema changes for revision 0018_guild_applications."""
    op.drop_index("ix_guild_apps_removal_thread_pending", table_name="guild_applications")
    op.drop_index("ix_guild_apps_removal_card_pending", table_name="guild_applications")
    op.drop_index("ix_guild_apps_thread_delete_after", table_name="guild_applications")
    op.drop_index("ix_guild_apps_keepalive", table_name="guild_applications")
    op.drop_index("ix_guild_apps_waitlist_pending_offered", table_name="guild_applications")
    op.drop_index("ix_guild_apps_draft_activity", table_name="guild_applications")
    op.drop_index("ix_guild_apps_guild_config_id", table_name="guild_applications")
    op.drop_index("ix_guild_apps_server_applicant_status", table_name="guild_applications")
    op.drop_index("ix_guild_apps_guild_status", table_name="guild_applications")
    op.drop_index("uq_guild_apps_thread_id", table_name="guild_applications")
    op.drop_index("uq_guild_apps_active_applicant", table_name="guild_applications")
    op.drop_table("guild_applications")

    op.drop_table("server_application_guild_questions")

    op.drop_index("ix_app_guild_roles_guild_order", table_name="server_application_guild_roles")
    op.drop_index("uq_app_guild_roles_reject_role", table_name="server_application_guild_roles")
    op.drop_index("uq_app_guild_roles_accept_role", table_name="server_application_guild_roles")
    op.drop_table("server_application_guild_roles")

    op.drop_index("ix_app_guilds_world_key", table_name="server_application_guilds")
    op.drop_index("ix_app_guilds_server_order", table_name="server_application_guilds")
    op.drop_index("uq_app_guilds_server_threads_parent", table_name="server_application_guilds")
    op.drop_index("uq_app_guilds_server_waitlist_channel", table_name="server_application_guilds")
    op.drop_index("uq_app_guilds_server_open_channel", table_name="server_application_guilds")
    op.drop_table("server_application_guilds")

    op.drop_table("server_application_configs")
