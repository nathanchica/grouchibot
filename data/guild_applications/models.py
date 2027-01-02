"""SQLAlchemy 2.0 ORM models for guild applications registered on `data.common.models.Base`."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.classicrank.models import ClassicRankGuildRecord
from data.common.models import (
    Base,
    CreatedAtMixin,
    OptionalSnowflake,
    Snowflake,
    TimestampMixin,
    UTCDateTime,
    str_enum_column,
)
from domain.classicrank.constants import (
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH,
    GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH,
    GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
    GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_PATTERN,
    GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH,
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    MANUAL_WAITLIST_ALLOWED_STATUSES,
    TERMINAL_GUILD_APPLICATION_STATUSES,
    THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationDraftStep,
    GuildApplicationResolutionReason,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from domain.user_settings.constants import USER_TIMEZONE_MAX_LENGTH, USER_TIMEZONE_PATTERN


def _sql_enum_values(values: tuple[GuildApplicationStatus, ...]) -> str:
    """Formats a tuple of status enum members as a SQL IN-list literal."""
    return ", ".join(f"'{member.value}'" for member in values)


_ACTIVE_STATUSES_SQL = _sql_enum_values(ACTIVE_GUILD_APPLICATION_STATUSES)
_OPEN_WAITLIST_PENDING_STATUSES_SQL = _sql_enum_values(
    (GuildApplicationStatus.OPEN, GuildApplicationStatus.WAITLIST_PENDING)
)
_WAITLIST_STATUSES_SQL = _sql_enum_values(WAITLIST_GUILD_APPLICATION_STATUSES)
_TERMINAL_STATUSES_SQL = _sql_enum_values(TERMINAL_GUILD_APPLICATION_STATUSES)
_MANUAL_WAITLIST_STATUSES_SQL = _sql_enum_values(MANUAL_WAITLIST_ALLOWED_STATUSES)
_THREAD_AUTO_DELETE_STATUSES_SQL = _sql_enum_values(THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES)


class ServerApplicationConfig(TimestampMixin, Base):
    """Per-server guild applications configuration isolated from `server_configs`."""

    __tablename__ = "server_application_configs"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    landing_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_status_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_status_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)

    guilds: Mapped[list["ServerApplicationGuild"]] = relationship(
        back_populates="application_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[ServerApplicationGuild.sort_order, ServerApplicationGuild.created_at, ServerApplicationGuild.id]",
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint(
            "landing_channel_id IS NULL OR landing_channel_id > 0",
            name="landing_channel_id_positive",
        ),
        CheckConstraint(
            "waitlist_status_channel_id IS NULL OR waitlist_status_channel_id > 0",
            name="waitlist_status_ch_positive",
        ),
        CheckConstraint(
            "waitlist_status_message_id IS NULL OR waitlist_status_message_id > 0",
            name="waitlist_status_msg_positive",
        ),
        CheckConstraint(
            "waitlist_role_id IS NULL OR waitlist_role_id > 0",
            name="waitlist_role_id_positive",
        ),
        CheckConstraint(
            "landing_channel_id IS NULL OR waitlist_status_channel_id IS NULL "
            "OR landing_channel_id != waitlist_status_channel_id",
            name="channels_distinct",
        ),
        CheckConstraint(
            "waitlist_status_message_id IS NULL OR waitlist_status_channel_id IS NOT NULL",
            name="waitlist_status_msg_ch_req",
        ),
    )


class ServerApplicationGuild(TimestampMixin, Base):
    """Per-guild application configuration registered under a server's applications hub."""

    __tablename__ = "server_application_guilds"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    server_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_application_configs.server_id",
            ondelete="CASCADE",
            name="fk_app_guilds_server_id",
        ),
        nullable=False,
    )
    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), nullable=False)
    normalized_guild_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        nullable=False,
    )
    guild_name: Mapped[str] = mapped_column(String(CLASSICRANK_GUILD_NAME_MAX_LENGTH), nullable=False)
    # Mutable integer (rather than Identity) so future guild reordering can update sort_order directly.
    sort_order: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    is_paused: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    description: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    questions_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    open_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    archive_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    threads_parent_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    welcome_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    show_waitlist_position: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    require_timezone: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    require_character: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    min_character_level: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    require_preferred_name: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    welcome_message: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_TEMPLATE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    rejection_message: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_TEMPLATE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    launcher_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    dashboard_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_index_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)

    application_config: Mapped["ServerApplicationConfig"] = relationship(
        back_populates="guilds",
        lazy="raise",
    )
    classicrank_guild: Mapped["ClassicRankGuildRecord"] = relationship(lazy="raise")
    roles: Mapped[list["ServerApplicationGuildRole"]] = relationship(
        back_populates="guild_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by=(
            "[ServerApplicationGuildRole.action_kind, "
            "ServerApplicationGuildRole.sort_order, "
            "ServerApplicationGuildRole.role_id]"
        ),
    )
    questions: Mapped[list["ServerApplicationGuildQuestion"]] = relationship(
        back_populates="guild_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[ServerApplicationGuildQuestion.position]",
    )

    __table_args__ = (
        # Link to the shared ClassicRank guild registry; RESTRICT prevents orphaned references.
        ForeignKeyConstraint(
            ["world", "normalized_guild_name"],
            ["classicrank_guilds.world", "classicrank_guilds.normalized_name"],
            ondelete="RESTRICT",
            name="fk_app_guilds_classicrank_guild",
        ),
        UniqueConstraint(
            "server_id",
            "world",
            "normalized_guild_name",
            name="uq_app_guilds_server_world_key",
        ),
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_guild_name ~ '[^[:space:]]'", name="guild_key_nonempty"),
        CheckConstraint("guild_name ~ '[^[:space:]]'", name="guild_name_nonempty"),
        CheckConstraint("sort_order >= 0", name="sort_order_nonnegative"),
        CheckConstraint("description IS NULL OR description ~ '[^[:space:]]'", name="description_nonempty"),
        CheckConstraint("questions_revision >= 0", name="questions_rev_nonnegative"),
        CheckConstraint("open_channel_id IS NULL OR open_channel_id > 0", name="open_channel_positive"),
        CheckConstraint(
            "waitlist_channel_id IS NULL OR waitlist_channel_id > 0",
            name="waitlist_channel_positive",
        ),
        CheckConstraint(
            "archive_channel_id IS NULL OR archive_channel_id > 0",
            name="archive_channel_positive",
        ),
        CheckConstraint(
            "threads_parent_channel_id IS NULL OR threads_parent_channel_id > 0",
            name="threads_parent_positive",
        ),
        CheckConstraint(
            "welcome_channel_id IS NULL OR welcome_channel_id > 0",
            name="welcome_channel_positive",
        ),
        CheckConstraint(
            "launcher_message_id IS NULL OR launcher_message_id > 0",
            name="launcher_msg_positive",
        ),
        CheckConstraint(
            "dashboard_message_id IS NULL OR dashboard_message_id > 0",
            name="dashboard_msg_positive",
        ),
        CheckConstraint(
            "waitlist_index_message_id IS NULL OR waitlist_index_message_id > 0",
            name="waitlist_index_msg_positive",
        ),
        # Prevent any two stateful channel slots on the same guild row from pointing to the same Discord channel.
        CheckConstraint(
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
            name="channels_distinct",
        ),
        # A minimum character level is only meaningful when character verification is enabled.
        CheckConstraint(
            "min_character_level IS NULL OR (require_character AND min_character_level > 0)",
            name="min_char_level_valid",
        ),
        CheckConstraint(
            "welcome_message IS NULL OR welcome_message ~ '[^[:space:]]'",
            name="welcome_msg_nonempty",
        ),
        CheckConstraint(
            "rejection_message IS NULL OR rejection_message ~ '[^[:space:]]'",
            name="rejection_msg_nonempty",
        ),
        # Enforce per-server uniqueness on dedicated Open, Waitlist, and Threads Parent channels.
        Index(
            "uq_app_guilds_server_open_channel",
            "server_id",
            "open_channel_id",
            unique=True,
            postgresql_where=text("open_channel_id IS NOT NULL"),
        ),
        Index(
            "uq_app_guilds_server_waitlist_channel",
            "server_id",
            "waitlist_channel_id",
            unique=True,
            postgresql_where=text("waitlist_channel_id IS NOT NULL"),
        ),
        Index(
            "uq_app_guilds_server_threads_parent",
            "server_id",
            "threads_parent_channel_id",
            unique=True,
            postgresql_where=text("threads_parent_channel_id IS NOT NULL"),
        ),
        Index("ix_app_guilds_server_order", "server_id", "sort_order", "created_at", "id"),
        Index("ix_app_guilds_world_key", "world", "normalized_guild_name"),
    )

    @property
    def accept_add_role_ids(self) -> list[int]:
        """Returns role IDs granted on acceptance in loaded order."""
        return [role.role_id for role in self.roles if role.action_kind == GuildApplicationRoleAction.ACCEPT_ADD]

    @property
    def accept_remove_role_ids(self) -> list[int]:
        """Returns role IDs removed on acceptance in loaded order."""
        return [role.role_id for role in self.roles if role.action_kind == GuildApplicationRoleAction.ACCEPT_REMOVE]

    @property
    def reject_add_role_ids(self) -> list[int]:
        """Returns role IDs granted on rejection in loaded order."""
        return [role.role_id for role in self.roles if role.action_kind == GuildApplicationRoleAction.REJECT_ADD]

    @property
    def reject_remove_role_ids(self) -> list[int]:
        """Returns role IDs removed on rejection in loaded order."""
        return [role.role_id for role in self.roles if role.action_kind == GuildApplicationRoleAction.REJECT_REMOVE]


class ServerApplicationGuildRole(CreatedAtMixin, Base):
    """Role mutation rule attached to a configured application guild outcome."""

    __tablename__ = "server_application_guild_roles"

    guild_config_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_application_guilds.id",
            ondelete="CASCADE",
            name="fk_app_guild_roles_guild_id",
        ),
        primary_key=True,
    )
    action_kind: Mapped[GuildApplicationRoleAction] = mapped_column(
        str_enum_column(GuildApplicationRoleAction, constraint_name="action_kind"),
        primary_key=True,
    )
    role_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    guild_config: Mapped["ServerApplicationGuild"] = relationship(
        back_populates="roles",
        lazy="raise",
    )

    __table_args__ = (
        CheckConstraint("role_id > 0", name="role_id_positive"),
        # Prevent the same role from appearing in both add and remove lists for the same outcome.
        Index(
            "uq_app_guild_roles_accept_role",
            "guild_config_id",
            "role_id",
            unique=True,
            postgresql_where=text("action_kind IN ('accept_add', 'accept_remove')"),
        ),
        Index(
            "uq_app_guild_roles_reject_role",
            "guild_config_id",
            "role_id",
            unique=True,
            postgresql_where=text("action_kind IN ('reject_add', 'reject_remove')"),
        ),
        Index("ix_app_guild_roles_guild_order", "guild_config_id", "action_kind", "sort_order", "role_id"),
    )


class ServerApplicationGuildQuestion(TimestampMixin, Base):
    """Ordered freeform application prompt configured for a guild."""

    __tablename__ = "server_application_guild_questions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    guild_config_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_application_guilds.id",
            ondelete="CASCADE",
            name="fk_app_guild_questions_guild_id",
        ),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    prompt: Mapped[str] = mapped_column(String(GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH), nullable=False)

    guild_config: Mapped["ServerApplicationGuild"] = relationship(
        back_populates="questions",
        lazy="raise",
    )

    __table_args__ = (
        # Deferrable uniqueness lets reorder transactions swap question positions inside one commit.
        UniqueConstraint(
            "guild_config_id",
            "position",
            name="uq_app_guild_questions_guild_pos",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(f"position BETWEEN 1 AND {GUILD_APPLICATIONS_MAX_QUESTIONS}", name="position_range"),
        CheckConstraint("prompt ~ '[^[:space:]]'", name="prompt_nonempty"),
    )


class GuildApplication(TimestampMixin, Base):
    """Persisted lifecycle record, snapshots, and Discord pointers for one guild application."""

    __tablename__ = "guild_applications"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # Nullable with ON DELETE SET NULL so removing a guild preserves historical application records.
    guild_config_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "server_application_guilds.id",
            ondelete="SET NULL",
            name="fk_guild_applications_guild_config_id",
        ),
        nullable=True,
        default=None,
    )
    server_id: Mapped[Snowflake]
    world: Mapped[str] = mapped_column(String(CLASSICRANK_WORLD_MAX_LENGTH, collation="C"), nullable=False)
    normalized_guild_name: Mapped[str] = mapped_column(
        String(CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH, collation="C"),
        nullable=False,
    )
    guild_name_snapshot: Mapped[str] = mapped_column(String(CLASSICRANK_GUILD_NAME_MAX_LENGTH), nullable=False)
    applicant_user_id: Mapped[Snowflake]
    applicant_username_snapshot: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    applicant_display_name_snapshot: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    transcript_filename: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    status: Mapped[GuildApplicationStatus] = mapped_column(
        str_enum_column(GuildApplicationStatus, constraint_name="status"),
        nullable=False,
        default=GuildApplicationStatus.DRAFT,
        server_default=text(f"'{GuildApplicationStatus.DRAFT.value}'"),
    )
    draft_step: Mapped[GuildApplicationDraftStep | None] = mapped_column(
        str_enum_column(GuildApplicationDraftStep, constraint_name="draft_step"),
        nullable=True,
        default=None,
    )
    # Prerequisite requirements are snapshotted at draft creation so later config edits only affect new drafts.
    req_timezone_snapshot: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    req_character_snapshot: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    min_character_level_snapshot: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    req_preferred_name_snapshot: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    timezone_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    character_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    preferred_name_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    prereqs_launcher_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    questions_revision_snapshot: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    # Use none_as_null=True so Python None binds as SQL NULL instead of JSON 'null'::jsonb.
    questions_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    questions_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    edit_prompt_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    thread_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    thread_status_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_prompt_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    card_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    card_message_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    # Monotonic counter bumped on every card delivery transition so stale async posts never overwrite newer cards.
    card_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    # Durable flag ensuring an overtaking in-place edit never swallows an undelivered Edit Answers .txt resend.
    card_resend_pending: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    waitlist_position: Mapped[int | None] = mapped_column(SmallInteger, nullable=True, default=None)
    waitlist_offered_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    waitlist_reminder_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    last_keepalive_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    is_manual_waitlist: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    waitlist_added_by_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    waitlist_note: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    # Snapshot the exact Waitlist Role ID granted so later config changes never strip the wrong role.
    assigned_waitlist_role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    timezone_snapshot: Mapped[str | None] = mapped_column(
        String(USER_TIMEZONE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    character_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    preferred_name_snapshot: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    questions_answers_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    answers_edited_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    resolved_by_user_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    resolution_reason: Mapped[GuildApplicationResolutionReason | None] = mapped_column(
        str_enum_column(GuildApplicationResolutionReason, constraint_name="resolution_reason"),
        nullable=True,
        default=None,
    )
    admin_note: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    rejection_message_override: Mapped[str | None] = mapped_column(
        String(GUILD_APPLICATION_TEMPLATE_MAX_LENGTH),
        nullable=True,
        default=None,
    )
    is_bypassed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    # Durable flags let startup/daily maintenance resume interrupted guild-removal fan-out without duplicates.
    removal_card_cleanup_pending: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    removal_thread_cleanup_pending: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    removal_archive_channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    removal_waitlist_role_cleanup_pending: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    removal_waitlist_role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    last_activity_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )
    thread_delete_after: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    thread_deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)

    guild_config: Mapped["ServerApplicationGuild | None"] = relationship(lazy="raise")

    __table_args__ = (
        # Deferrable unique constraint allows shifting waitlist positions in place within one transaction.
        # Multiple NULL positions are permitted in PostgreSQL for non-waitlist statuses.
        UniqueConstraint(
            "server_id",
            "world",
            "normalized_guild_name",
            "waitlist_position",
            name="uq_guild_apps_waitlist_pos",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint(f"world ~ '{CLASSICRANK_WORLD_PATTERN}'", name="world_format"),
        CheckConstraint("normalized_guild_name ~ '[^[:space:]]'", name="guild_key_nonempty"),
        CheckConstraint("guild_name_snapshot ~ '[^[:space:]]'", name="guild_name_snapshot_nonempty"),
        CheckConstraint("applicant_user_id > 0", name="applicant_user_id_positive"),
        CheckConstraint(
            "applicant_username_snapshot IS NULL OR applicant_username_snapshot ~ '[^[:space:]]'",
            name="applicant_username_nonempty",
        ),
        CheckConstraint(
            "applicant_display_name_snapshot IS NULL OR applicant_display_name_snapshot ~ '[^[:space:]]'",
            name="applicant_display_name_nonempty",
        ),
        CheckConstraint(
            f"transcript_filename IS NULL OR transcript_filename ~ '{GUILD_APPLICATION_TRANSCRIPT_FILENAME_PATTERN}'",
            name="transcript_filename_format",
        ),
        CheckConstraint("status = 'draft' OR draft_step IS NULL", name="draft_step_status"),
        CheckConstraint(
            "min_character_level_snapshot IS NULL OR (req_character_snapshot AND min_character_level_snapshot > 0)",
            name="min_char_level_snapshot_valid",
        ),
        CheckConstraint(
            "prereqs_launcher_message_id IS NULL OR prereqs_launcher_message_id > 0",
            name="prereqs_launcher_msg_positive",
        ),
        CheckConstraint(
            "questions_message_id IS NULL OR questions_message_id > 0",
            name="questions_msg_positive",
        ),
        CheckConstraint(
            "edit_prompt_message_id IS NULL OR edit_prompt_message_id > 0",
            name="edit_prompt_msg_positive",
        ),
        CheckConstraint("thread_id IS NULL OR thread_id > 0", name="thread_id_positive"),
        CheckConstraint(
            "thread_status_message_id IS NULL OR thread_status_message_id > 0",
            name="thread_status_msg_positive",
        ),
        CheckConstraint(
            "waitlist_prompt_message_id IS NULL OR waitlist_prompt_message_id > 0",
            name="waitlist_prompt_msg_positive",
        ),
        CheckConstraint(
            "card_channel_id IS NULL OR card_channel_id > 0",
            name="card_channel_id_positive",
        ),
        CheckConstraint(
            "card_message_id IS NULL OR card_message_id > 0",
            name="card_message_id_positive",
        ),
        CheckConstraint(
            "removal_archive_channel_id IS NULL OR (removal_archive_channel_id > 0 AND status = 'guild_removed')",
            name="removal_archive_ch_positive",
        ),
        CheckConstraint("(card_channel_id IS NULL) = (card_message_id IS NULL)", name="card_pointer_pair"),
        CheckConstraint("card_revision >= 0", name="card_revision_nonnegative"),
        CheckConstraint(
            "is_manual_waitlist = (waitlist_added_by_user_id IS NOT NULL)",
            name="manual_waitlist_added_by_pair",
        ),
        CheckConstraint(
            "waitlist_added_by_user_id IS NULL OR waitlist_added_by_user_id > 0",
            name="waitlist_added_by_positive",
        ),
        CheckConstraint(
            f"NOT is_manual_waitlist OR status IN ({_MANUAL_WAITLIST_STATUSES_SQL})",
            name="manual_waitlist_status",
        ),
        CheckConstraint(
            "waitlist_note IS NULL OR (is_manual_waitlist AND waitlist_note ~ '[^[:space:]]')",
            name="waitlist_note_valid",
        ),
        CheckConstraint(
            "assigned_waitlist_role_id IS NULL OR assigned_waitlist_role_id > 0",
            name="assigned_waitlist_role_pos",
        ),
        CheckConstraint(
            "removal_waitlist_role_id IS NULL OR (removal_waitlist_role_id > 0 AND status = 'guild_removed')",
            name="removal_waitlist_role_valid",
        ),
        CheckConstraint(
            "NOT removal_waitlist_role_cleanup_pending "
            "OR (status = 'guild_removed' AND removal_waitlist_role_id IS NOT NULL)",
            name="removal_wl_role_cleanup_valid",
        ),
        CheckConstraint(
            "questions_revision_snapshot IS NULL OR questions_revision_snapshot >= 0",
            name="questions_rev_snapshot_nonneg",
        ),
        CheckConstraint(
            "questions_snapshot IS NULL OR jsonb_typeof(questions_snapshot) = 'array'",
            name="questions_snapshot_array",
        ),
        # Require a valid 1..100 waitlist position iff the row is currently in a waitlist status.
        CheckConstraint(
            f"(status IN ({_WAITLIST_STATUSES_SQL}) AND waitlist_position IS NOT NULL "
            f"AND waitlist_position BETWEEN 1 AND {GUILD_APPLICATIONS_MAX_WAITLIST_SIZE}) "
            f"OR (status NOT IN ({_WAITLIST_STATUSES_SQL}) AND waitlist_position IS NULL)",
            name="waitlist_position_status",
        ),
        CheckConstraint(
            f"status NOT IN ({_WAITLIST_STATUSES_SQL}) OR waitlist_offered_at IS NOT NULL",
            name="waitlist_pending_offered_at",
        ),
        CheckConstraint(
            "waitlist_reminder_sent_at IS NULL OR waitlist_offered_at IS NOT NULL",
            name="waitlist_reminder_requires_offer",
        ),
        CheckConstraint(
            f"timezone_snapshot IS NULL OR timezone_snapshot ~ '{USER_TIMEZONE_PATTERN}'",
            name="timezone_snapshot_format",
        ),
        CheckConstraint(
            "character_snapshot IS NULL OR jsonb_typeof(character_snapshot) = 'object'",
            name="character_snapshot_object",
        ),
        CheckConstraint(
            "preferred_name_snapshot IS NULL OR preferred_name_snapshot ~ '[^[:space:]]'",
            name="preferred_name_nonempty",
        ),
        CheckConstraint(
            "questions_answers_snapshot IS NULL OR jsonb_typeof(questions_answers_snapshot) = 'array'",
            name="qa_snapshot_array",
        ),
        CheckConstraint(
            f"(status = 'draft' AND submitted_at IS NULL) "
            f"OR (status IN ({_OPEN_WAITLIST_PENDING_STATUSES_SQL}) AND submitted_at IS NOT NULL) "
            "OR (status = 'waitlisted' AND (submitted_at IS NOT NULL OR is_manual_waitlist)) "
            f"OR status IN ({_TERMINAL_STATUSES_SQL})",
            name="submitted_at_status",
        ),
        CheckConstraint(
            "answers_edited_at IS NULL OR submitted_at IS NOT NULL",
            name="answers_edited_requires_submit",
        ),
        CheckConstraint(
            f"(status IN ({_TERMINAL_STATUSES_SQL}) AND resolved_at IS NOT NULL) "
            f"OR (status NOT IN ({_TERMINAL_STATUSES_SQL}) AND resolved_at IS NULL)",
            name="resolved_at_status",
        ),
        CheckConstraint(
            f"resolved_by_user_id IS NULL OR (resolved_by_user_id > 0 AND status IN ({_TERMINAL_STATUSES_SQL}))",
            name="resolved_by_user_valid",
        ),
        CheckConstraint(
            f"resolution_reason IS NULL OR status IN ({_TERMINAL_STATUSES_SQL})",
            name="resolution_reason_terminal",
        ),
        # Require internal Reason on rejected rows; optional Note on accepted rows; NULL otherwise.
        CheckConstraint(
            "(status = 'rejected' AND admin_note IS NOT NULL AND admin_note ~ '[^[:space:]]') "
            "OR (status = 'accepted' AND (admin_note IS NULL OR admin_note ~ '[^[:space:]]')) "
            "OR (status NOT IN ('accepted', 'rejected') AND admin_note IS NULL)",
            name="admin_note_valid",
        ),
        CheckConstraint(
            "rejection_message_override IS NULL "
            "OR (status = 'rejected' AND rejection_message_override ~ '[^[:space:]]')",
            name="rejection_override_valid",
        ),
        CheckConstraint("NOT is_bypassed OR status = 'accepted'", name="bypassed_requires_accepted"),
        # Only submitted or manual-waitlist guild-removed applications require archive/card cleanup.
        CheckConstraint(
            "NOT removal_card_cleanup_pending "
            "OR (status = 'guild_removed' AND (submitted_at IS NOT NULL OR is_manual_waitlist))",
            name="removal_card_cleanup_valid",
        ),
        CheckConstraint(
            "NOT removal_thread_cleanup_pending OR (status = 'guild_removed' AND thread_id IS NOT NULL)",
            name="removal_thread_cleanup_valid",
        ),
        # Guard ON DELETE SET NULL so active applications can never silently lose their guild config link.
        CheckConstraint(
            f"guild_config_id IS NOT NULL OR status IN ({_TERMINAL_STATUSES_SQL})",
            name="active_requires_guild_config",
        ),
        CheckConstraint(
            "thread_delete_after IS NULL OR status IN ('accepted', 'rejected') "
            "OR (status = 'waitlisted' AND thread_id IS NOT NULL)",
            name="thread_delete_after_status",
        ),
        # Keep thread_deleted_at strictly on terminal rows so active recovery never skips Day-7 cleanup later.
        CheckConstraint(
            f"thread_deleted_at IS NULL OR status IN ({_TERMINAL_STATUSES_SQL})",
            name="thread_deleted_at_terminal",
        ),
        # Enforce at most one active application per (server, guild, applicant).
        Index(
            "uq_guild_apps_active_applicant",
            "server_id",
            "world",
            "normalized_guild_name",
            "applicant_user_id",
            unique=True,
            postgresql_where=text(f"status IN ({_ACTIVE_STATUSES_SQL})"),
        ),
        Index(
            "uq_guild_apps_thread_id",
            "thread_id",
            unique=True,
            postgresql_where=text("thread_id IS NOT NULL"),
        ),
        Index("ix_guild_apps_guild_status", "server_id", "world", "normalized_guild_name", "status"),
        Index("ix_guild_apps_server_applicant_status", "server_id", "applicant_user_id", "status"),
        Index(
            "ix_guild_apps_guild_config_id",
            "guild_config_id",
            postgresql_where=text("guild_config_id IS NOT NULL"),
        ),
        Index(
            "ix_guild_apps_draft_activity",
            "last_activity_at",
            postgresql_where=text("status = 'draft'"),
        ),
        Index(
            "ix_guild_apps_waitlist_pending_offered",
            "waitlist_offered_at",
            postgresql_where=text("status = 'waitlist_pending'"),
        ),
        Index(
            "ix_guild_apps_keepalive",
            "last_keepalive_at",
            postgresql_where=text("status = 'open'"),
        ),
        Index(
            "ix_guild_apps_thread_delete_after",
            "thread_delete_after",
            postgresql_where=text(
                f"status IN ({_THREAD_AUTO_DELETE_STATUSES_SQL}) "
                "AND thread_id IS NOT NULL AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
            ),
        ),
        Index(
            "ix_guild_apps_removal_card_pending",
            "id",
            postgresql_where=text("removal_card_cleanup_pending"),
        ),
        Index(
            "ix_guild_apps_removal_thread_pending",
            "id",
            postgresql_where=text("removal_thread_cleanup_pending"),
        ),
        Index(
            "ix_guild_apps_removal_wl_role_pending",
            "id",
            postgresql_where=text("removal_waitlist_role_cleanup_pending"),
        ),
    )
