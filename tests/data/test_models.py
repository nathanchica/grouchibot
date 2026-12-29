import ast
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import DateTime, create_mock_engine, insert, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

import data.models as data_models
from data.availability.constants import (
    AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS,
    AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS,
    AVAILABILITY_SLOT_MINUTES,
    DAYS_PER_WEEK,
    MAX_OVERRIDE_END_MINUTE,
    MINUTES_PER_DAY,
    USER_MAX_AVAILABILITY_OVERRIDES,
    AvailabilityClearScope,
    AvailabilityOverrideMode,
)
from data.availability.models import (
    UserAvailabilityOverride,
    UserAvailabilityOverrideWindow,
    UserAvailabilityProfile,
    UserAvailabilityWindow,
)
from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterMemberRecord,
    ClassicRankGuildRosterSnapshotRecord,
)
from data.client import UnsupportedPostgreSQLVersionError
from data.common.models import Base, UTCDateTime, ensure_utc_datetime
from data.fame.constants import (
    MENTION_COMMAND_FAME_SOURCES,
    FameSource,
    FameTransactionType,
)
from data.fame.models import FameMessage, FameMessageTarget, FameTransaction, UserFameTotal
from data.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from data.guild_roster_watch.models import (
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from data.metrics.constants import (
    GLOBAL_METRIC_SERVER_ID,
    METRIC_KEY_MAX_LENGTH,
    METRIC_KEY_PATTERN,
    MetricActorType,
    MetricUserType,
)
from data.metrics.models import UsageDailyActor, UsageDailyCounter, UsageDailySnapshot
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PARTY_RESERVED_ALIASES,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation_v2.constants import (
    RotationAccess,
    RotationBlockSource,
    RotationBlockState,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationOptOutReason,
    RotationPlaytimeEndReason,
    RotationStatus,
)
from data.rotation_v2.models import (
    Rotation,
    RotationBlock,
    RotationCheckin,
    RotationFillRequest,
    RotationLeader,
    RotationMember,
    RotationOptOut,
    RotationPlaytimeSession,
    RotationPlaytimeTotal,
    RotationSlot,
    RotationSlotPriority,
    RotationTeam,
)
from data.server_config.constants import (
    DEFAULT_EMBED_COLOR,
    EMBED_COLOR_VALUES,
    EmbedColor,
    ServerConfigRoleType,
)
from data.server_config.models import ServerConfig, ServerConfigRole
from data.timeout.models import UserTimeout
from data.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    USER_MAX_CHARACTERS,
)
from data.user_characters.models import UserCharacter
from data.user_settings.constants import USER_TIMEZONE_MAX_LENGTH, USER_TIMEZONE_PATTERN
from data.user_settings.models import UserSettings

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "classicrank_characters",
        "classicrank_character_daily_history",
        "classicrank_guilds",
        "classicrank_guild_roster_members",
        "classicrank_guild_roster_snapshots",
        "daily_levelup_posts",
        "guild_roster_watch_posts",
        "server_configs",
        "server_config_roles",
        "server_daily_levelup_configs",
        "server_daily_levelup_roles",
        "server_guild_roster_watch_configs",
        "server_guild_roster_watch_guilds",
        "user_fame_totals",
        "fame_transactions",
        "fame_messages",
        "fame_message_targets",
        "parties",
        "party_leaders",
        "party_members",
        "rotations",
        "rotation_leaders",
        "rotation_members",
        "rotation_teams",
        "rotation_slots",
        "rotation_slot_priorities",
        "rotation_blocks",
        "rotation_checkins",
        "rotation_fill_requests",
        "rotation_opt_outs",
        "rotation_playtime_sessions",
        "rotation_playtime_totals",
        "user_availability_profiles",
        "user_availability_windows",
        "user_availability_overrides",
        "user_availability_override_windows",
        "user_timeouts",
        "user_characters",
        "user_settings",
        "usage_daily_counters",
        "usage_daily_actors",
        "usage_daily_snapshots",
    }
)

FORBIDDEN_IMPORT_ROOTS: frozenset[str] = frozenset(
    {
        "bot",
        "cogs",
        "command_docs",
        "discord",
        "handlers",
        "services",
        "views",
    }
)


def _compile_table_ddl(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return str(CreateTable(table).compile(dialect=postgresql.dialect()))


def _compile_index_ddls(table_name: str) -> dict[str, str]:
    table = Base.metadata.tables[table_name]
    dialect = postgresql.dialect()
    return {idx.name: str(CreateIndex(idx).compile(dialect=dialect)) for idx in table.indexes if idx.name is not None}


def test_all_domain_models_registered_and_compile_to_postgres_ddl():
    configure_mappers()

    assert data_models.Base is Base
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES

    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        assert len(table.name.encode("utf-8")) <= 63, f"Table name {table.name!r} exceeds 63 bytes"
        for column in table.columns:
            assert len(column.name.encode("utf-8")) <= 63, f"Column {table.name}.{column.name} exceeds 63 bytes"
        for constraint in table.constraints:
            if isinstance(constraint.name, str):
                assert len(constraint.name.encode("utf-8")) <= 63, (
                    f"Constraint {constraint.name!r} on {table.name} exceeds 63 bytes"
                )
        for idx in table.indexes:
            if isinstance(idx.name, str):
                assert len(idx.name.encode("utf-8")) <= 63, f"Index {idx.name!r} on {table.name} exceeds 63 bytes"
        table_sql = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in table_sql
        for idx in table.indexes:
            index_sql = str(CreateIndex(idx).compile(dialect=dialect))
            assert f"INDEX {idx.name}" in index_sql


def test_metadata_create_all_enforces_minimum_postgresql_version():
    executed_ddl: list[str] = []

    def _capture_ddl(sql, *_multiparams, **_params) -> None:
        executed_ddl.append(str(sql.compile(dialect=postgresql.dialect())))

    old_pg_engine = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    old_pg_engine.dialect.server_version_info = (14, 12)
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        Base.metadata.create_all(old_pg_engine, checkfirst=False)
    assert executed_ddl == []

    pg15_engine = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    pg15_engine.dialect.server_version_info = (15, 0)
    Base.metadata.create_all(pg15_engine, checkfirst=False)
    assert any("CREATE TABLE rotation_fill_requests" in ddl for ddl in executed_ddl)


def test_server_configs_and_roles_postgres_ddl():
    configs_sql = _compile_table_ddl("server_configs")
    assert "server_id BIGINT NOT NULL" in configs_sql
    assert "embed_color VARCHAR(32) DEFAULT 'aqua' NOT NULL" in configs_sql
    assert "party_divider_role_id BIGINT" in configs_sql
    assert "party_divider_role_id BIGINT NOT NULL" not in configs_sql
    assert "fame_emoji_id TEXT" in configs_sql
    assert "defame_emoji_id TEXT" in configs_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in configs_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in configs_sql
    assert "CONSTRAINT pk_server_configs PRIMARY KEY (server_id)" in configs_sql
    assert "CONSTRAINT ck_server_configs_distinct_fame_emojis CHECK" in configs_sql
    assert "CONSTRAINT ck_server_configs_embed_color CHECK" in configs_sql
    assert (
        "CONSTRAINT ck_server_configs_fame_emoji_id_nonempty CHECK "
        "(fame_emoji_id IS NULL OR fame_emoji_id ~ '[^[:space:]]')" in configs_sql
    )
    assert (
        "CONSTRAINT ck_server_configs_defame_emoji_id_nonempty CHECK "
        "(defame_emoji_id IS NULL OR defame_emoji_id ~ '[^[:space:]]')" in configs_sql
    )
    assert "btrim(" not in configs_sql

    roles_sql = _compile_table_ddl("server_config_roles")
    assert "server_id BIGINT NOT NULL" in roles_sql
    assert "role_id BIGINT NOT NULL" in roles_sql
    assert "role_type VARCHAR(32) NOT NULL" in roles_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in roles_sql
    assert "CONSTRAINT pk_server_config_roles PRIMARY KEY (server_id, role_id)" in roles_sql
    assert "REFERENCES server_configs (server_id) ON DELETE CASCADE" in roles_sql
    assert "CONSTRAINT ck_server_config_roles_role_id_positive CHECK (role_id > 0)" in roles_sql
    assert "CONSTRAINT ck_server_config_roles_role_type CHECK (role_type IN ('admin', 'blocked'))" in roles_sql

    role_indexes = _compile_index_ddls("server_config_roles")
    assert "ix_server_config_roles_server_type" in role_indexes
    assert "ON server_config_roles (server_id, role_type)" in role_indexes["ix_server_config_roles_server_type"]


def test_daily_levelup_postgres_ddl():
    configs_sql = _compile_table_ddl("server_daily_levelup_configs")
    assert "server_id BIGINT NOT NULL" in configs_sql
    assert "channel_id BIGINT" in configs_sql
    assert "channel_id BIGINT NOT NULL" not in configs_sql
    assert "message TEXT" in configs_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in configs_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in configs_sql
    assert "CONSTRAINT pk_server_daily_levelup_configs PRIMARY KEY (server_id)" in configs_sql
    assert "CONSTRAINT ck_server_daily_levelup_configs_server_id_positive CHECK (server_id > 0)" in configs_sql
    assert (
        "CONSTRAINT ck_server_daily_levelup_configs_channel_id_positive "
        "CHECK (channel_id IS NULL OR channel_id > 0)" in configs_sql
    )
    assert (
        "CONSTRAINT ck_server_daily_levelup_configs_message_valid CHECK "
        "(message IS NULL OR (message ~ '[^[:space:]]' AND char_length(message) <= 500))" in configs_sql
    )
    assert "server_configs" not in configs_sql

    roles_sql = _compile_table_ddl("server_daily_levelup_roles")
    assert "server_id BIGINT NOT NULL" in roles_sql
    assert "role_id BIGINT NOT NULL" in roles_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in roles_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in roles_sql
    assert "CONSTRAINT pk_server_daily_levelup_roles PRIMARY KEY (server_id, role_id)" in roles_sql
    assert (
        "CONSTRAINT fk_server_daily_levelup_roles_server_id FOREIGN KEY(server_id) "
        "REFERENCES server_daily_levelup_configs (server_id) ON DELETE CASCADE" in roles_sql
    )
    assert "CONSTRAINT ck_server_daily_levelup_roles_role_id_positive CHECK (role_id > 0)" in roles_sql

    role_indexes = _compile_index_ddls("server_daily_levelup_roles")
    assert "ix_server_daily_levelup_roles_server_order" in role_indexes
    assert (
        "ON server_daily_levelup_roles (server_id, sort_order, role_id)"
        in role_indexes["ix_server_daily_levelup_roles_server_order"]
    )

    posts_sql = _compile_table_ddl("daily_levelup_posts")
    assert "CONSTRAINT pk_daily_levelup_posts PRIMARY KEY (server_id, utc_day)" in posts_sql
    assert "CONSTRAINT ck_daily_levelup_posts_server_id_positive CHECK (server_id > 0)" in posts_sql
    assert "CONSTRAINT ck_daily_levelup_posts_levelup_count_nonnegative CHECK (levelup_count >= 0)" in posts_sql

    posts_indexes = _compile_index_ddls("daily_levelup_posts")
    assert (
        posts_indexes["ix_daily_levelup_posts_day_server"]
        == "CREATE INDEX ix_daily_levelup_posts_day_server ON daily_levelup_posts (utc_day, server_id)"
    )


def test_fame_postgres_ddl():
    totals_sql = _compile_table_ddl("user_fame_totals")
    assert "server_id BIGINT NOT NULL" in totals_sql
    assert "user_id BIGINT NOT NULL" in totals_sql
    assert "total_fame BIGINT DEFAULT 0 NOT NULL" in totals_sql
    assert "last_famed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in totals_sql
    assert "CONSTRAINT pk_user_fame_totals PRIMARY KEY (server_id, user_id)" in totals_sql

    totals_indexes = _compile_index_ddls("user_fame_totals")
    assert (
        "ON user_fame_totals (server_id, total_fame DESC, user_id)"
        in totals_indexes["ix_user_fame_totals_server_ranking"]
    )

    tx_sql = _compile_table_ddl("fame_transactions")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in tx_sql
    assert "transaction_type VARCHAR(32) DEFAULT 'standard' NOT NULL" in tx_sql
    assert "CONSTRAINT pk_fame_transactions PRIMARY KEY (id)" in tx_sql
    assert "CONSTRAINT ck_fame_transactions_no_self_fame_standard CHECK" in tx_sql
    assert (
        "CONSTRAINT ck_fame_transactions_source_id_nonempty CHECK (source_id IS NULL OR source_id ~ '[^[:space:]]')"
        in tx_sql
    )
    assert (
        "CONSTRAINT ck_fame_transactions_idempotency_key_nonempty CHECK "
        "(idempotency_key IS NULL OR idempotency_key ~ '[^[:space:]]')" in tx_sql
    )
    assert "btrim(" not in tx_sql

    tx_indexes = _compile_index_ddls("fame_transactions")
    assert tx_indexes["uq_fame_transactions_server_source_source_id_giver_receiver"] == (
        "CREATE UNIQUE INDEX uq_fame_transactions_server_source_source_id_giver_receiver "
        "ON fame_transactions (server_id, source, source_id, giver_id, receiver_id) "
        "WHERE source_id IS NOT NULL"
    )
    assert tx_indexes["uq_fame_transactions_server_idempotency_giver_receiver"] == (
        "CREATE UNIQUE INDEX uq_fame_transactions_server_idempotency_giver_receiver "
        "ON fame_transactions (server_id, idempotency_key, giver_id, receiver_id) "
        "WHERE idempotency_key IS NOT NULL"
    )
    assert "timestamp DESC" in tx_indexes["ix_fame_transactions_server_timestamp"]
    assert "timestamp DESC" in tx_indexes["ix_fame_transactions_server_type_timestamp"]
    assert (
        tx_indexes["ix_fame_transactions_server_receiver_timestamp"]
        == "CREATE INDEX ix_fame_transactions_server_receiver_timestamp "
        "ON fame_transactions (server_id, receiver_id, timestamp DESC) INCLUDE (amount)"
    )
    assert "timestamp DESC" in tx_indexes["ix_fame_transactions_server_giver_timestamp"]

    assert "fame_reply_reaction" in tx_sql

    messages_sql = _compile_table_ddl("fame_messages")
    assert "message_id BIGINT NOT NULL" in messages_sql
    assert "server_id BIGINT NOT NULL" in messages_sql
    assert "channel_id BIGINT NOT NULL" in messages_sql
    assert "actor_id BIGINT NOT NULL" in messages_sql
    assert "reply_message_id BIGINT" in messages_sql
    assert "reply_message_id BIGINT NOT NULL" not in messages_sql
    assert "reaction_emoji TEXT NOT NULL" in messages_sql
    assert "emoji_display TEXT NOT NULL" in messages_sql
    assert "join_count BIGINT DEFAULT 0 NOT NULL" in messages_sql
    assert "CONSTRAINT pk_fame_messages PRIMARY KEY (message_id)" in messages_sql
    assert "CONSTRAINT ck_fame_messages_message_id_positive CHECK (message_id > 0)" in messages_sql
    assert "CONSTRAINT ck_fame_messages_server_id_positive CHECK (server_id > 0)" in messages_sql
    assert "CONSTRAINT ck_fame_messages_channel_id_positive CHECK (channel_id > 0)" in messages_sql
    assert "CONSTRAINT ck_fame_messages_actor_id_positive CHECK (actor_id > 0)" in messages_sql
    assert (
        "CONSTRAINT ck_fame_messages_reply_message_id_positive "
        "CHECK (reply_message_id IS NULL OR reply_message_id > 0)" in messages_sql
    )
    assert "CONSTRAINT ck_fame_messages_reaction_emoji_nonempty CHECK (reaction_emoji ~ '[^[:space:]]')" in messages_sql
    assert "CONSTRAINT ck_fame_messages_emoji_display_nonempty CHECK (emoji_display ~ '[^[:space:]]')" in messages_sql
    assert "CONSTRAINT ck_fame_messages_join_count_nonnegative CHECK (join_count >= 0)" in messages_sql

    message_targets_sql = _compile_table_ddl("fame_message_targets")
    assert "message_id BIGINT NOT NULL" in message_targets_sql
    assert "target_id BIGINT NOT NULL" in message_targets_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in message_targets_sql
    assert "CONSTRAINT pk_fame_message_targets PRIMARY KEY (message_id, target_id)" in message_targets_sql
    assert "REFERENCES fame_messages (message_id) ON DELETE CASCADE" in message_targets_sql
    assert "CONSTRAINT ck_fame_message_targets_target_id_positive CHECK (target_id > 0)" in message_targets_sql

    message_target_indexes = _compile_index_ddls("fame_message_targets")
    assert (
        "ON fame_message_targets (message_id, sort_order, target_id)"
        in message_target_indexes["ix_fame_message_targets_message_order"]
    )


def test_party_postgres_ddl():
    parties_sql = _compile_table_ddl("parties")
    assert "id UUID NOT NULL" in parties_sql
    assert f"name VARCHAR({PARTY_NAME_MAX_LENGTH}) NOT NULL" in parties_sql
    assert f'alias VARCHAR({PARTY_ALIAS_MAX_LENGTH}) COLLATE "C" NOT NULL' in parties_sql
    assert f"description VARCHAR({PARTY_DESCRIPTION_MAX_LENGTH})" in parties_sql
    assert "role_id BIGINT" in parties_sql
    assert "role_id BIGINT NOT NULL" not in parties_sql
    assert "channel_id BIGINT" in parties_sql
    assert "channel_id BIGINT NOT NULL" not in parties_sql
    assert "CONSTRAINT pk_parties PRIMARY KEY (id)" in parties_sql
    assert "CONSTRAINT uq_parties_server_id_alias UNIQUE (server_id, alias)" in parties_sql
    assert "CONSTRAINT ck_parties_role_id_positive CHECK (role_id IS NULL OR role_id > 0)" in parties_sql
    assert "CONSTRAINT ck_parties_channel_id_positive CHECK (channel_id IS NULL OR channel_id > 0)" in parties_sql
    assert "CONSTRAINT ck_parties_name_nonempty CHECK (name ~ '[^[:space:]]')" in parties_sql
    assert f"CONSTRAINT ck_parties_alias_format CHECK (alias ~ '{PARTY_ALIAS_PATTERN}')" in parties_sql
    assert (
        "CONSTRAINT ck_parties_description_nonempty CHECK (description IS NULL OR description ~ '[^[:space:]]')"
        in parties_sql
    )
    assert "party_kind" not in parties_sql
    assert "btrim(" not in parties_sql

    party_indexes = _compile_index_ddls("parties")
    assert "ix_parties_server_alias_prefix" not in party_indexes
    assert (
        party_indexes["uq_parties_server_role_id"]
        == "CREATE UNIQUE INDEX uq_parties_server_role_id ON parties (server_id, role_id) WHERE role_id IS NOT NULL"
    )
    assert (
        party_indexes["uq_parties_server_channel_id"] == "CREATE UNIQUE INDEX uq_parties_server_channel_id "
        "ON parties (server_id, channel_id) WHERE channel_id IS NOT NULL"
    )

    leaders_sql = _compile_table_ddl("party_leaders")
    assert "party_id UUID NOT NULL" in leaders_sql
    assert "user_id BIGINT NOT NULL" in leaders_sql
    assert "promoted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in leaders_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in leaders_sql
    assert "CONSTRAINT pk_party_leaders PRIMARY KEY (party_id, user_id)" in leaders_sql
    assert "REFERENCES parties (id) ON DELETE CASCADE" in leaders_sql

    leader_indexes = _compile_index_ddls("party_leaders")
    assert "ON party_leaders (user_id, party_id)" in leader_indexes["ix_party_leaders_user_party"]
    assert (
        "ON party_leaders (party_id, promoted_at, sort_order, user_id)"
        in leader_indexes["ix_party_leaders_party_order"]
    )

    members_sql = _compile_table_ddl("party_members")
    assert "party_id UUID NOT NULL" in members_sql
    assert "user_id BIGINT NOT NULL" in members_sql
    assert "membership_type VARCHAR(32) DEFAULT 'permanent' NOT NULL" in members_sql
    assert f"bio VARCHAR({PARTY_BIO_MAX_LENGTH})" in members_sql
    assert "expires_at TIMESTAMP WITH TIME ZONE" in members_sql
    assert "CONSTRAINT pk_party_members PRIMARY KEY (party_id, user_id)" in members_sql
    assert "REFERENCES parties (id) ON DELETE CASCADE" in members_sql
    assert "CONSTRAINT ck_party_members_bio_nonempty CHECK (bio IS NULL OR bio ~ '[^[:space:]]')" in members_sql
    assert "btrim(" not in members_sql
    assert (
        "CONSTRAINT ck_party_members_membership_expiration_consistency CHECK "
        "((membership_type = 'permanent' AND expires_at IS NULL) OR "
        "(membership_type = 'temporary' AND expires_at IS NOT NULL AND expires_at > joined_at))" in members_sql
    )

    member_indexes = _compile_index_ddls("party_members")
    assert (
        member_indexes["ix_party_members_user_party"]
        == "CREATE INDEX ix_party_members_user_party ON party_members (user_id, party_id) INCLUDE (expires_at)"
    )
    assert "ON party_members (party_id, joined_at, user_id)" in member_indexes["ix_party_members_party_joined_at"]
    assert (
        member_indexes["ix_party_members_expires_at"]
        == "CREATE INDEX ix_party_members_expires_at ON party_members (expires_at) WHERE expires_at IS NOT NULL"
    )


def test_user_timeouts_postgres_ddl():
    timeouts_sql = _compile_table_ddl("user_timeouts")
    assert "server_id BIGINT NOT NULL" in timeouts_sql
    assert "user_id BIGINT NOT NULL" in timeouts_sql
    assert "moderator_id BIGINT NOT NULL" in timeouts_sql
    assert "expires_at TIMESTAMP WITH TIME ZONE NOT NULL" in timeouts_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in timeouts_sql
    assert "CONSTRAINT pk_user_timeouts PRIMARY KEY (server_id, user_id)" in timeouts_sql
    assert "CONSTRAINT ck_user_timeouts_no_self_timeout CHECK (user_id <> moderator_id)" in timeouts_sql
    assert "CONSTRAINT ck_user_timeouts_expires_after_created CHECK (expires_at > created_at)" in timeouts_sql

    timeout_indexes = _compile_index_ddls("user_timeouts")
    assert "ON user_timeouts (server_id, expires_at)" in timeout_indexes["ix_user_timeouts_server_expires_at"]
    assert "ON user_timeouts (expires_at)" in timeout_indexes["ix_user_timeouts_expires_at"]


def test_user_settings_postgres_ddl():
    settings_sql = _compile_table_ddl("user_settings")
    assert "user_id BIGINT NOT NULL" in settings_sql
    assert f"timezone VARCHAR({USER_TIMEZONE_MAX_LENGTH})" in settings_sql
    assert f"timezone VARCHAR({USER_TIMEZONE_MAX_LENGTH}) NOT NULL" not in settings_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in settings_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in settings_sql
    assert "CONSTRAINT pk_user_settings PRIMARY KEY (user_id)" in settings_sql
    assert "CONSTRAINT ck_user_settings_user_id_positive CHECK (user_id > 0)" in settings_sql
    assert (
        f"CONSTRAINT ck_user_settings_timezone_format CHECK (timezone IS NULL OR timezone ~ '{USER_TIMEZONE_PATTERN}')"
        in settings_sql
    )

    settings_indexes = _compile_index_ddls("user_settings")
    assert settings_indexes == {}


def test_user_availability_postgres_ddl():
    profiles_sql = _compile_table_ddl("user_availability_profiles")
    assert "user_id BIGINT NOT NULL" in profiles_sql
    assert "is_paused BOOLEAN DEFAULT false NOT NULL" in profiles_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in profiles_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in profiles_sql
    assert "CONSTRAINT pk_user_availability_profiles PRIMARY KEY (user_id)" in profiles_sql
    assert "CONSTRAINT ck_user_availability_profiles_user_id_positive CHECK (user_id > 0)" in profiles_sql
    assert (
        "CONSTRAINT fk_user_availability_profiles_user_id_user_settings "
        "FOREIGN KEY(user_id) REFERENCES user_settings (user_id) ON DELETE CASCADE" in profiles_sql
    )
    assert _compile_index_ddls("user_availability_profiles") == {}

    windows_sql = _compile_table_ddl("user_availability_windows")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in windows_sql
    assert "user_id BIGINT NOT NULL" in windows_sql
    assert "day_of_week SMALLINT NOT NULL" in windows_sql
    assert "start_minute SMALLINT NOT NULL" in windows_sql
    assert "end_minute SMALLINT NOT NULL" in windows_sql
    assert "CONSTRAINT pk_user_availability_windows PRIMARY KEY (id)" in windows_sql
    assert "CONSTRAINT ck_user_availability_windows_user_id_positive CHECK (user_id > 0)" in windows_sql
    assert (
        f"CONSTRAINT ck_user_availability_windows_day_of_week_range "
        f"CHECK (day_of_week >= 0 AND day_of_week < {DAYS_PER_WEEK})" in windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_windows_start_minute_range "
        f"CHECK (start_minute >= 0 AND start_minute < {MINUTES_PER_DAY})" in windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_windows_end_minute_range "
        f"CHECK (end_minute > start_minute AND end_minute <= {MINUTES_PER_DAY})" in windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_windows_slot_granularity "
        f"CHECK (mod(start_minute, {AVAILABILITY_SLOT_MINUTES}) = 0 "
        f"AND mod(end_minute, {AVAILABILITY_SLOT_MINUTES}) = 0)" in windows_sql
    )
    assert (
        "CONSTRAINT fk_user_avail_windows_user_id_profiles "
        "FOREIGN KEY(user_id) REFERENCES user_availability_profiles (user_id) ON DELETE CASCADE" in windows_sql
    )

    window_indexes = _compile_index_ddls("user_availability_windows")
    assert window_indexes["uq_user_avail_windows_user_day_start"] == (
        "CREATE UNIQUE INDEX uq_user_avail_windows_user_day_start "
        "ON user_availability_windows (user_id, day_of_week, start_minute) INCLUDE (end_minute)"
    )

    overrides_sql = _compile_table_ddl("user_availability_overrides")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in overrides_sql
    assert "user_id BIGINT NOT NULL" in overrides_sql
    assert "override_date DATE NOT NULL" in overrides_sql
    assert "override_mode VARCHAR(32) NOT NULL" in overrides_sql
    assert "CONSTRAINT pk_user_availability_overrides PRIMARY KEY (id)" in overrides_sql
    assert "CONSTRAINT uq_user_avail_overrides_user_date UNIQUE (user_id, override_date)" in overrides_sql
    assert "CONSTRAINT ck_user_availability_overrides_user_id_positive CHECK (user_id > 0)" in overrides_sql
    assert (
        "CONSTRAINT ck_user_availability_overrides_override_mode CHECK (override_mode IN ('replace', 'add'))"
        in overrides_sql
    )
    assert (
        "CONSTRAINT fk_user_avail_overrides_user_id_profiles "
        "FOREIGN KEY(user_id) REFERENCES user_availability_profiles (user_id) ON DELETE CASCADE" in overrides_sql
    )

    override_indexes = _compile_index_ddls("user_availability_overrides")
    assert override_indexes["ix_user_avail_overrides_date"] == (
        "CREATE INDEX ix_user_avail_overrides_date ON user_availability_overrides (override_date)"
    )

    override_windows_sql = _compile_table_ddl("user_availability_override_windows")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in override_windows_sql
    assert "override_id BIGINT NOT NULL" in override_windows_sql
    assert "start_minute SMALLINT NOT NULL" in override_windows_sql
    assert "end_minute SMALLINT NOT NULL" in override_windows_sql
    assert "CONSTRAINT pk_user_availability_override_windows PRIMARY KEY (id)" in override_windows_sql
    assert (
        f"CONSTRAINT ck_user_availability_override_windows_start_minute_range "
        f"CHECK (start_minute >= 0 AND start_minute < {MINUTES_PER_DAY})" in override_windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_override_windows_end_minute_range "
        f"CHECK (end_minute > start_minute AND end_minute <= {MAX_OVERRIDE_END_MINUTE})" in override_windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_override_windows_duration_max_day "
        f"CHECK (end_minute - start_minute <= {MINUTES_PER_DAY})" in override_windows_sql
    )
    assert (
        f"CONSTRAINT ck_user_availability_override_windows_slot_granularity "
        f"CHECK (mod(start_minute, {AVAILABILITY_SLOT_MINUTES}) = 0 "
        f"AND mod(end_minute, {AVAILABILITY_SLOT_MINUTES}) = 0)" in override_windows_sql
    )
    assert (
        "CONSTRAINT fk_user_avail_override_windows_override_id "
        "FOREIGN KEY(override_id) REFERENCES user_availability_overrides (id) ON DELETE CASCADE" in override_windows_sql
    )

    override_window_indexes = _compile_index_ddls("user_availability_override_windows")
    assert override_window_indexes["uq_user_avail_override_windows_override_start"] == (
        "CREATE UNIQUE INDEX uq_user_avail_override_windows_override_start "
        "ON user_availability_override_windows (override_id, start_minute) INCLUDE (end_minute)"
    )


def test_user_characters_postgres_ddl():
    chars_sql = _compile_table_ddl("user_characters")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in chars_sql
    assert "user_id BIGINT NOT NULL" in chars_sql
    assert f"name VARCHAR({USER_CHARACTER_NAME_MAX_LENGTH}) NOT NULL" in chars_sql
    assert f'normalized_name VARCHAR({USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH}) COLLATE "C" NOT NULL' in chars_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in chars_sql
    assert "CONSTRAINT pk_user_characters PRIMARY KEY (id)" in chars_sql
    assert "CONSTRAINT uq_user_characters_normalized_name UNIQUE (normalized_name)" in chars_sql
    assert "uq_user_characters_user_id_normalized_name" not in chars_sql
    assert "CONSTRAINT ck_user_characters_user_id_positive CHECK (user_id > 0)" in chars_sql
    assert "CONSTRAINT ck_user_characters_name_nonempty CHECK (name ~ '[^[:space:]]')" in chars_sql
    assert (
        "CONSTRAINT ck_user_characters_normalized_name_nonempty CHECK (normalized_name ~ '[^[:space:]]')" in chars_sql
    )

    char_indexes = _compile_index_ddls("user_characters")
    assert (
        char_indexes["ix_user_characters_user_created_at"]
        == "CREATE INDEX ix_user_characters_user_created_at ON user_characters (user_id, created_at, id)"
    )


def test_classicrank_characters_postgres_ddl():
    cr_sql = _compile_table_ddl("classicrank_characters")
    assert f'world VARCHAR({CLASSICRANK_WORLD_MAX_LENGTH}) COLLATE "C" NOT NULL' in cr_sql
    assert f'normalized_name VARCHAR({CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH}) COLLATE "C" NOT NULL' in cr_sql
    assert f"name VARCHAR({CLASSICRANK_CHARACTER_NAME_MAX_LENGTH}) NOT NULL" in cr_sql
    assert f"display_name VARCHAR({CLASSICRANK_CHARACTER_NAME_MAX_LENGTH}) NOT NULL" in cr_sql
    assert "level BIGINT NOT NULL" in cr_sql
    assert f"job VARCHAR({CLASSICRANK_TEXT_FIELD_MAX_LENGTH})" in cr_sql
    assert "job_tier BIGINT" in cr_sql
    assert f"job_tier_label VARCHAR({CLASSICRANK_TEXT_FIELD_MAX_LENGTH})" in cr_sql
    assert f"family VARCHAR({CLASSICRANK_TEXT_FIELD_MAX_LENGTH})" in cr_sql
    assert "fame BIGINT NOT NULL" in cr_sql
    assert "overall_rank BIGINT" in cr_sql
    assert "job_rank BIGINT" in cr_sql
    assert "fame_rank BIGINT" in cr_sql
    assert "photo_url TEXT" in cr_sql
    assert "verified BOOLEAN" in cr_sql
    assert "last_checked TIMESTAMP WITH TIME ZONE" in cr_sql
    assert "level_updated TIMESTAMP WITH TIME ZONE" in cr_sql
    assert "profile_url TEXT" in cr_sql
    assert "source_as_of TIMESTAMP WITH TIME ZONE" in cr_sql
    assert "fetched_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in cr_sql
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in cr_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in cr_sql
    assert "CONSTRAINT pk_classicrank_characters PRIMARY KEY (world, normalized_name)" in cr_sql
    assert f"CONSTRAINT ck_classicrank_characters_world_format CHECK (world ~ '{CLASSICRANK_WORLD_PATTERN}')" in cr_sql
    assert "CONSTRAINT ck_classicrank_characters_level_nonnegative CHECK (level >= 0)" in cr_sql
    assert (
        "CONSTRAINT ck_classicrank_characters_overall_rank_positive CHECK (overall_rank IS NULL OR overall_rank > 0)"
        in cr_sql
    )
    assert "btrim(" not in cr_sql

    cr_indexes = _compile_index_ddls("classicrank_characters")
    assert (
        cr_indexes["ix_classicrank_characters_world_fetched_at"]
        == "CREATE INDEX ix_classicrank_characters_world_fetched_at ON classicrank_characters (world, fetched_at)"
    )


def test_guild_roster_watch_and_classicrank_guild_postgres_ddl():
    guilds_sql = _compile_table_ddl("classicrank_guilds")
    assert "CONSTRAINT pk_classicrank_guilds PRIMARY KEY (world, normalized_name)" in guilds_sql
    assert "guild_masters TEXT[] DEFAULT '{}' NOT NULL" in guilds_sql
    assert "average_level DOUBLE PRECISION" in guilds_sql
    assert "guild_power_score DOUBLE PRECISION" in guilds_sql
    assert "average_level < 'Infinity'::double precision" in guilds_sql
    assert "top15_average_level < 'Infinity'::double precision" in guilds_sql
    assert "guild_power_score < 'Infinity'::double precision" in guilds_sql

    guild_indexes = _compile_index_ddls("classicrank_guilds")
    assert "ix_classicrank_guilds_world_fetched_at" in guild_indexes

    roster_sql = _compile_table_ddl("classicrank_guild_roster_members")
    assert (
        "CONSTRAINT pk_classicrank_guild_roster_members "
        "PRIMARY KEY (world, normalized_guild_name, normalized_name)" in roster_sql
    )
    assert "CONSTRAINT fk_cr_guild_roster_members_guild" in roster_sql
    assert "ON DELETE CASCADE" in roster_sql
    assert "probably_left BOOLEAN DEFAULT false NOT NULL" in roster_sql

    snaps_sql = _compile_table_ddl("classicrank_guild_roster_snapshots")
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in snaps_sql
    assert "CONSTRAINT uq_cr_guild_roster_snaps_id_world_guild UNIQUE (id, world, normalized_guild_name)" in snaps_sql
    assert "snapshot_kind IN ('daily', 'registration')" in snaps_sql
    assert "member_count = coalesce(array_length(member_names, 1), 0)" in snaps_sql

    snap_indexes = _compile_index_ddls("classicrank_guild_roster_snapshots")
    assert "uq_cr_guild_roster_snaps_daily" in snap_indexes
    assert "WHERE snapshot_kind = 'daily'" in snap_indexes["uq_cr_guild_roster_snaps_daily"]
    assert "ix_cr_guild_roster_snaps_daily_lookup" in snap_indexes

    watch_cfg_sql = _compile_table_ddl("server_guild_roster_watch_configs")
    assert "CONSTRAINT pk_server_guild_roster_watch_configs PRIMARY KEY (server_id)" in watch_cfg_sql
    assert "server_configs" not in watch_cfg_sql

    watch_guilds_sql = _compile_table_ddl("server_guild_roster_watch_guilds")
    assert (
        "CONSTRAINT pk_server_guild_roster_watch_guilds "
        "PRIMARY KEY (server_id, world, normalized_guild_name)" in watch_guilds_sql
    )
    assert "ON DELETE CASCADE" in watch_guilds_sql
    assert "ON DELETE RESTRICT" in watch_guilds_sql
    assert (
        "FOREIGN KEY(baseline_snapshot_id, world, normalized_guild_name) "
        "REFERENCES classicrank_guild_roster_snapshots (id, world, normalized_guild_name)" in watch_guilds_sql
    )

    watch_guild_indexes = _compile_index_ddls("server_guild_roster_watch_guilds")
    assert set(watch_guild_indexes) == {
        "ix_guild_watch_guilds_server_order",
        "ix_guild_watch_guilds_world_key",
        "ix_guild_watch_guilds_baseline",
    }

    posts_sql = _compile_table_ddl("guild_roster_watch_posts")
    assert "CONSTRAINT pk_guild_roster_watch_posts PRIMARY KEY (server_id, utc_day)" in posts_sql
    assert "ix_guild_roster_watch_posts_day_server" in _compile_index_ddls("guild_roster_watch_posts")


def test_metrics_postgres_ddl():
    counters_sql = _compile_table_ddl("usage_daily_counters")
    assert "day DATE NOT NULL" in counters_sql
    assert "server_id BIGINT NOT NULL" in counters_sql
    assert f"metric_key VARCHAR({METRIC_KEY_MAX_LENGTH}) NOT NULL" in counters_sql
    assert "user_type VARCHAR(32) NOT NULL" in counters_sql
    assert "count BIGINT DEFAULT 0 NOT NULL" in counters_sql
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in counters_sql
    assert "CONSTRAINT pk_usage_daily_counters PRIMARY KEY (day, server_id, metric_key, user_type)" in counters_sql
    assert "CONSTRAINT ck_usage_daily_counters_server_id_nonnegative CHECK (server_id >= 0)" in counters_sql
    assert (
        f"CONSTRAINT ck_usage_daily_counters_metric_key_format CHECK (metric_key ~ '{METRIC_KEY_PATTERN}')"
        in counters_sql
    )
    assert "CONSTRAINT ck_usage_daily_counters_count_nonnegative CHECK (count >= 0)" in counters_sql
    assert (
        "CONSTRAINT ck_usage_daily_counters_user_type CHECK (user_type IN ('admin', 'regular', 'system', 'unknown'))"
        in counters_sql
    )

    counter_indexes = _compile_index_ddls("usage_daily_counters")
    assert (
        "ON usage_daily_counters (day, metric_key, user_type)" in counter_indexes["ix_usage_daily_counters_day_metric"]
    )
    assert "day DESC" in counter_indexes["ix_usage_daily_counters_server_day"]

    actors_sql = _compile_table_ddl("usage_daily_actors")
    assert "day DATE NOT NULL" in actors_sql
    assert "server_id BIGINT NOT NULL" in actors_sql
    assert "user_id BIGINT NOT NULL" in actors_sql
    assert "user_type VARCHAR(32) NOT NULL" in actors_sql
    assert "first_seen_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in actors_sql
    assert "last_seen_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in actors_sql
    assert "CONSTRAINT pk_usage_daily_actors PRIMARY KEY (day, server_id, user_id)" in actors_sql
    assert "CONSTRAINT ck_usage_daily_actors_server_id_positive CHECK (server_id > 0)" in actors_sql
    assert "CONSTRAINT ck_usage_daily_actors_user_id_positive CHECK (user_id > 0)" in actors_sql
    assert (
        "CONSTRAINT ck_usage_daily_actors_last_seen_after_first_seen CHECK (last_seen_at >= first_seen_at)"
        in actors_sql
    )
    assert (
        "CONSTRAINT ck_usage_daily_actors_user_type CHECK (user_type IN ('admin', 'regular', 'unknown'))" in actors_sql
    )

    actor_indexes = _compile_index_ddls("usage_daily_actors")
    assert "ON usage_daily_actors (day, user_type, user_id)" in actor_indexes["ix_usage_daily_actors_day_user_type"]
    assert "ON usage_daily_actors (user_id, day)" in actor_indexes["ix_usage_daily_actors_user_day"]

    snapshots_sql = _compile_table_ddl("usage_daily_snapshots")
    assert "day DATE NOT NULL" in snapshots_sql
    assert "server_id BIGINT NOT NULL" in snapshots_sql
    assert "member_count BIGINT DEFAULT 0 NOT NULL" in snapshots_sql
    assert "active_parties BIGINT DEFAULT 0 NOT NULL" in snapshots_sql
    assert "active_party_members BIGINT DEFAULT 0 NOT NULL" in snapshots_sql
    assert "has_custom_config BOOLEAN DEFAULT false NOT NULL" in snapshots_sql
    assert "captured_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in snapshots_sql
    assert "CONSTRAINT pk_usage_daily_snapshots PRIMARY KEY (day, server_id)" in snapshots_sql
    assert "CONSTRAINT ck_usage_daily_snapshots_server_id_positive CHECK (server_id > 0)" in snapshots_sql
    assert "CONSTRAINT ck_usage_daily_snapshots_member_count_nonnegative CHECK (member_count >= 0)" in snapshots_sql
    assert "CONSTRAINT ck_usage_daily_snapshots_active_parties_nonnegative CHECK (active_parties >= 0)" in snapshots_sql
    assert (
        "CONSTRAINT ck_usage_daily_snapshots_active_party_members_nonnegative CHECK (active_party_members >= 0)"
        in snapshots_sql
    )

    snapshot_indexes = _compile_index_ddls("usage_daily_snapshots")
    assert snapshot_indexes == {}


def test_orm_model_instantiation_repr_and_properties():
    curr_time = datetime.now(UTC)
    party_id = uuid4()

    config = ServerConfig(
        server_id=111,
        embed_color=DEFAULT_EMBED_COLOR,
        roles=[
            ServerConfigRole(server_id=111, role_id=10, role_type=ServerConfigRoleType.ADMIN),
            ServerConfigRole(server_id=111, role_id=20, role_type=ServerConfigRoleType.BLOCKED),
            ServerConfigRole(server_id=111, role_id=30, role_type=ServerConfigRoleType.ADMIN),
        ],
    )
    assert config.admin_role_ids == [10, 30]
    assert config.blocked_role_ids == [20]
    assert repr(config) == "<ServerConfig server_id=111>"
    assert repr(config.roles[0]) == "<ServerConfigRole server_id=111, role_id=10>"

    transient_party = Party(
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
    )
    assert repr(transient_party) == "<Party (transient)>"
    assert transient_party.channel_id is None

    party = Party(
        id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        created_by=222,
        leaders=[
            PartyLeader(party_id=party_id, user_id=222, promoted_at=curr_time),
            PartyLeader(party_id=party_id, user_id=333, promoted_at=curr_time + timedelta(seconds=5)),
        ],
        members=[
            PartyMember(
                party_id=party_id,
                user_id=222,
                membership_type=PartyMembershipType.PERMANENT,
                joined_at=curr_time,
            ),
        ],
    )
    assert party.leader_ids == [222, 333]
    assert repr(party) == f"<Party id={party_id!r}>"
    assert repr(party.leaders[0]) == f"<PartyLeader party_id={party_id!r}, user_id=222>"
    assert repr(party.members[0]) == f"<PartyMember party_id={party_id!r}, user_id=222>"

    team_id = uuid4()
    slot_id = uuid4()
    checkin_id = uuid4()
    fill_id = uuid4()
    session_id = uuid4()

    transient_rotation = Rotation(server_id=111, channel_id=555, name="Ludi", alias="ludi", created_by=222)
    assert repr(transient_rotation) == "<Rotation (transient)>"

    rotation = Rotation(
        id=party_id,
        server_id=111,
        channel_id=555,
        name="Ludi Rotation",
        alias="ludi",
        access=RotationAccess.PUBLIC,
        status=RotationStatus.RUNNING,
        horizon_end_utc=curr_time + timedelta(hours=24),
        started_at=curr_time,
        created_by=222,
        leaders=[RotationLeader(rotation_id=party_id, user_id=222, promoted_at=curr_time)],
        members=[RotationMember(rotation_id=party_id, user_id=222, joined_at=curr_time)],
        teams=[
            RotationTeam(
                id=team_id,
                rotation_id=party_id,
                name="Team 1",
                slots=[
                    RotationSlot(
                        id=slot_id,
                        rotation_id=party_id,
                        team_id=team_id,
                        name="Top Platform",
                        priorities=[
                            RotationSlotPriority(
                                slot_id=slot_id,
                                user_id=222,
                                rotation_id=party_id,
                                added_at=curr_time,
                            ),
                        ],
                    )
                ],
            )
        ],
    )
    assert repr(rotation) == f"<Rotation id={party_id!r}>"
    assert repr(rotation.leaders[0]) == f"<RotationLeader rotation_id={party_id!r}, user_id=222>"
    assert repr(rotation.members[0]) == f"<RotationMember rotation_id={party_id!r}, user_id=222>"
    assert repr(rotation.teams[0]) == f"<RotationTeam id={team_id!r}>"
    assert repr(rotation.teams[0].slots[0]) == f"<RotationSlot id={slot_id!r}>"
    assert repr(rotation.teams[0].slots[0].priorities[0]) == f"<RotationSlotPriority slot_id={slot_id!r}, user_id=222>"

    rotation_block = RotationBlock(
        slot_id=slot_id,
        block_start_utc=curr_time,
        rotation_id=party_id,
        server_id=111,
        user_id=222,
        source=RotationBlockSource.AUTO,
        state=RotationBlockState.UNCONFIRMED,
    )
    assert repr(rotation_block) == f"<RotationBlock slot_id={slot_id!r}, block_start_utc={curr_time!r}>"

    rotation_checkin = RotationCheckin(
        id=checkin_id,
        rotation_id=party_id,
        slot_id=slot_id,
        user_id=222,
        shift_start_utc=curr_time,
        shift_end_utc=curr_time + timedelta(hours=2),
        status=RotationCheckinStatus.PINGED,
        pinged_at=curr_time - timedelta(minutes=15),
        deadline_at=curr_time - timedelta(minutes=5),
    )
    assert repr(rotation_checkin) == f"<RotationCheckin id={checkin_id!r}>"

    rotation_fill = RotationFillRequest(
        id=fill_id,
        rotation_id=party_id,
        slot_id=slot_id,
        holder_user_id=222,
        requested_by_user_id=222,
        reason=RotationFillReason.COVER_REQUESTED,
        gap_start_utc=curr_time,
        gap_end_utc=curr_time + timedelta(hours=2),
        current_target_block_utc=curr_time,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=[333],
    )
    assert repr(rotation_fill) == f"<RotationFillRequest id={fill_id!r}>"

    rotation_opt_out = RotationOptOut(
        rotation_id=party_id,
        user_id=222,
        block_start_utc=curr_time,
        reason=RotationOptOutReason.COVER_REQUESTED,
        created_at=curr_time,
    )
    assert (
        repr(rotation_opt_out)
        == f"<RotationOptOut rotation_id={party_id!r}, user_id=222, block_start_utc={curr_time!r}>"
    )

    rotation_session = RotationPlaytimeSession(
        id=session_id,
        rotation_id=party_id,
        server_id=111,
        slot_id=slot_id,
        user_id=222,
        started_at=curr_time,
    )
    assert repr(rotation_session) == f"<RotationPlaytimeSession id={session_id!r}>"

    rotation_total = RotationPlaytimeTotal(rotation_id=party_id, user_id=222, total_seconds=3600)
    assert repr(rotation_total) == f"<RotationPlaytimeTotal rotation_id={party_id!r}, user_id=222>"

    total = UserFameTotal(server_id=111, user_id=222, total_fame=5, last_famed_at=curr_time)
    assert repr(total) == "<UserFameTotal server_id=111, user_id=222>"

    tx = FameTransaction(
        server_id=111,
        giver_id=222,
        receiver_id=333,
        amount=1,
        transaction_type=FameTransactionType.STANDARD,
        source=FameSource.FAME_RAISE_COMMAND,
    )
    assert repr(tx) == "<FameTransaction (transient)>"

    fame_message = FameMessage(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reply_message_id=1000,
        reaction_emoji="👍",
        emoji_display="👍",
        join_count=0,
        created_at=curr_time,
        targets=[
            FameMessageTarget(message_id=999, target_id=222),
            FameMessageTarget(message_id=999, target_id=333),
            FameMessageTarget(message_id=999, target_id=444),
        ],
    )
    assert fame_message.target_ids == [222, 333, 444]
    assert fame_message.display_target_ids == [333, 444]
    assert repr(fame_message) == "<FameMessage message_id=999>"
    assert repr(fame_message.targets[0]) == "<FameMessageTarget message_id=999, target_id=222>"

    timeout = UserTimeout(
        server_id=111,
        user_id=333,
        moderator_id=222,
        created_at=curr_time,
        expires_at=curr_time + timedelta(minutes=15),
    )
    assert repr(timeout) == "<UserTimeout server_id=111, user_id=333>"

    transient_settings = UserSettings(timezone="America/Los_Angeles")
    assert repr(transient_settings) == "<UserSettings (transient)>"

    settings = UserSettings(user_id=222, timezone="America/Los_Angeles", created_at=curr_time, updated_at=curr_time)
    assert repr(settings) == "<UserSettings user_id=222>"

    transient_avail_profile = UserAvailabilityProfile(created_at=curr_time, updated_at=curr_time)
    assert repr(transient_avail_profile) == "<UserAvailabilityProfile (transient)>"

    transient_avail_window = UserAvailabilityWindow(
        user_id=222,
        day_of_week=0,
        start_minute=1080,
        end_minute=1380,
    )
    assert repr(transient_avail_window) == "<UserAvailabilityWindow (transient)>"
    assert transient_avail_window.duration_minutes == 300

    avail_window = UserAvailabilityWindow(
        id=11,
        user_id=222,
        day_of_week=0,
        start_minute=1080,
        end_minute=1380,
    )
    assert repr(avail_window) == "<UserAvailabilityWindow id=11>"
    assert avail_window.to_window().duration_minutes == 300

    transient_override_win = UserAvailabilityOverrideWindow(
        override_id=21,
        start_minute=1260,
        end_minute=1560,
    )
    assert repr(transient_override_win) == "<UserAvailabilityOverrideWindow (transient)>"
    assert transient_override_win.duration_minutes == 300
    assert transient_override_win.spills_overnight is True

    override_win = UserAvailabilityOverrideWindow(
        id=31,
        override_id=21,
        start_minute=1260,
        end_minute=1560,
    )
    assert repr(override_win) == "<UserAvailabilityOverrideWindow id=31>"
    assert override_win.to_window().spills_overnight is True

    same_day_override_win = UserAvailabilityOverrideWindow(
        id=32,
        override_id=22,
        start_minute=600,
        end_minute=1440,
    )
    assert same_day_override_win.spills_overnight is False

    transient_override = UserAvailabilityOverride(
        user_id=222,
        override_date=date(2026, 12, 18),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=[],
    )
    assert repr(transient_override) == "<UserAvailabilityOverride (transient)>"
    assert transient_override.is_day_off is True

    avail_override = UserAvailabilityOverride(
        id=21,
        user_id=222,
        override_date=date(2026, 12, 19),
        override_mode=AvailabilityOverrideMode.ADD,
        windows=[override_win],
    )
    assert repr(avail_override) == "<UserAvailabilityOverride id=21>"
    assert avail_override.is_day_off is False
    assert avail_override.to_override().windows[0].end_minute == 1560

    day_off_override = UserAvailabilityOverride(
        id=22,
        user_id=222,
        override_date=date(2026, 12, 24),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=[],
    )
    assert day_off_override.to_override().is_day_off is True

    avail_profile = UserAvailabilityProfile(
        user_id=222,
        created_at=curr_time,
        updated_at=curr_time,
        windows=[avail_window],
        overrides=[avail_override, day_off_override],
    )
    assert repr(avail_profile) == "<UserAvailabilityProfile user_id=222>"
    avail_snapshot = avail_profile.to_snapshot()
    assert avail_snapshot.user_id == 222
    assert avail_snapshot.has_availability is True
    assert avail_snapshot.is_paused is False
    assert len(avail_snapshot.weekly_windows) == 1
    assert len(avail_snapshot.overrides) == 2

    paused_profile = UserAvailabilityProfile(
        user_id=222,
        is_paused=True,
        created_at=curr_time,
        updated_at=curr_time,
        windows=[avail_window],
        overrides=[],
    )
    assert paused_profile.to_snapshot().is_paused is True

    transient_char = UserCharacter(user_id=222, name="Hero", normalized_name="hero", created_at=curr_time)
    assert repr(transient_char) == "<UserCharacter (transient)>"

    char = UserCharacter(id=7, user_id=222, name="Hero", normalized_name="hero", created_at=curr_time)
    assert repr(char) == "<UserCharacter id=7>"

    transient_cr = ClassicRankCharacterRecord(name="Asianeu", display_name="Asianeu", level=94, fame=220)
    assert repr(transient_cr) == "<ClassicRankCharacterRecord (transient)>"

    cr_record = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="asianeu",
        name="Asianeu",
        display_name="Asianeu",
        level=94,
        fame=220,
        guild_name="Hive",
        fetched_at=curr_time,
        created_at=curr_time,
        updated_at=curr_time,
    )
    assert repr(cr_record) == "<ClassicRankCharacterRecord world='windia', normalized_name='asianeu'>"
    assert cr_record.to_character().guild_name == "Hive"
    cloned_cr = cr_record.clone()
    assert cloned_cr is not cr_record
    assert cloned_cr.guild_name == "Hive"

    guild_record = ClassicRankGuildRecord(
        world="windia",
        normalized_name="chanei",
        name="ChaneI",
        display_name="Chanel",
        members=1,
        guild_masters=["Leader"],
        guild_power_score=41.27,
        guild_power_rank=415,
        guild_power_world_rank=301,
        guild_power_rank_yesterday=420,
        roster_members=[
            ClassicRankGuildRosterMemberRecord(
                world="windia",
                normalized_guild_name="chanei",
                normalized_name="lumi",
                name="Lumi",
                level=54,
                job="Cleric",
                role="Member",
                guild_master=False,
                probably_left=True,
            )
        ],
    )
    dto_guild = guild_record.to_guild(include_roster=True)
    assert dto_guild.name == "ChaneI"
    assert dto_guild.display_name == "Chanel"
    assert dto_guild.guild_power is not None and dto_guild.guild_power.score == 41.27
    assert len(dto_guild.roster) == 1
    assert dto_guild.roster[0].probably_left is True

    watch_cfg = ServerGuildRosterWatchConfig(
        server_id=111,
        channel_id=555,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=111,
                world="windia",
                normalized_guild_name="chanei",
                guild_name="ChaneI",
                baseline_snapshot_id=7,
            )
        ],
    )
    assert watch_cfg.watched_guild_names == ["ChaneI"]
    assert GUILD_ROSTER_WATCH_MAX_GUILDS == 10
    assert repr(ClassicRankGuildRosterSnapshotRecord(id=7)) == "<ClassicRankGuildRosterSnapshotRecord id=7>"
    # Transient records without guild_masters initialized convert safely without raising TypeError.
    transient_guild = ClassicRankGuildRecord(world="windia", normalized_name="solo", name="Solo", members=0)
    assert transient_guild.to_guild().guild_masters == ()

    counter = UsageDailyCounter(
        day=date(2026, 12, 9),
        server_id=GLOBAL_METRIC_SERVER_ID,
        metric_key="db.retry.attempted",
        user_type=MetricUserType.SYSTEM,
        count=2,
        updated_at=curr_time,
    )
    assert repr(counter) == (
        "<UsageDailyCounter day=datetime.date(2026, 12, 9), server_id=0, "
        "metric_key='db.retry.attempted', user_type=<MetricUserType.SYSTEM: 'system'>>"
    )

    actor = UsageDailyActor(
        day=date(2026, 12, 9),
        server_id=111,
        user_id=222,
        user_type=MetricActorType.REGULAR,
        first_seen_at=curr_time,
        last_seen_at=curr_time,
    )
    assert repr(actor) == "<UsageDailyActor day=datetime.date(2026, 12, 9), server_id=111, user_id=222>"

    snapshot = UsageDailySnapshot(
        day=date(2026, 12, 9),
        server_id=111,
        member_count=50,
        active_parties=3,
        active_party_members=12,
        has_custom_config=True,
        captured_at=curr_time,
    )
    assert repr(snapshot) == "<UsageDailySnapshot day=datetime.date(2026, 12, 9), server_id=111>"


def test_domain_constants_and_enums():
    assert set(EmbedColor) == set(EMBED_COLOR_VALUES)
    assert DEFAULT_EMBED_COLOR.hex_value == 0x00FFFF
    assert isinstance(MENTION_COMMAND_FAME_SOURCES, frozenset)
    assert set(MENTION_COMMAND_FAME_SOURCES) == {
        FameSource.FAME_MENTION_COMMAND,
        FameSource.DEFAME_MENTION_COMMAND,
    }
    assert len(PARTY_RESERVED_ALIASES) == 17
    assert {"create", "list", "view", "join", "leave", "avail", "move", "mv"}.issubset(PARTY_RESERVED_ALIASES)
    assert USER_MAX_CHARACTERS == 10
    assert USER_CHARACTER_NAME_MAX_LENGTH == 25
    assert USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH == 75
    assert AVAILABILITY_SLOT_MINUTES == 30
    assert MINUTES_PER_DAY == 1440
    assert MAX_OVERRIDE_END_MINUTE == 2880
    assert DAYS_PER_WEEK == 7
    assert USER_MAX_AVAILABILITY_OVERRIDES == 60
    assert AVAILABILITY_OVERRIDE_MAX_HORIZON_DAYS == 90
    assert AVAILABILITY_OVERRIDE_SWEEP_GRACE_DAYS == 2
    assert [m.value for m in AvailabilityOverrideMode] == ["replace", "add"]
    assert [s.value for s in AvailabilityClearScope] == ["all", "weekly", "special"]
    assert [a.value for a in RotationAccess] == ["public", "private"]
    assert [s.value for s in RotationStatus] == ["stopped", "running"]
    assert [s.value for s in RotationBlockSource] == ["auto", "manual", "claim", "seed"]
    assert [s.value for s in RotationBlockState] == ["unconfirmed", "confirmed", "needs_cover"]
    assert [c.value for c in RotationCheckinStatus] == [
        "pinged",
        "confirmed",
        "declined",
        "expired",
        "cancelled",
    ]
    assert [r.value for r in RotationFillReason] == [
        "cover_requested",
        "checkin_declined",
        "checkin_expired",
        "shift_dropped",
        "slot_unassigned",
        "member_removed",
        "restricted",
        "rotation_started",
    ]
    assert [s.value for s in RotationFillStatus] == ["active", "filled", "expired", "cancelled"]
    assert [r.value for r in RotationOptOutReason] == [
        "cover_requested",
        "checkin_declined",
        "checkin_expired",
        "shift_dropped",
        "slot_unassigned",
    ]
    assert [r.value for r in RotationPlaytimeEndReason] == [
        "shift_ended",
        "claimed_handoff",
        "dropped",
        "unassigned",
        "overwritten",
        "swapped",
        "member_removed",
        "restricted",
        "rotation_stopped",
        "slot_deleted",
    ]


def test_all_relationships_use_lazy_raise():
    configure_mappers()
    relationships = [
        (mapper.class_.__name__, rel.key, rel.lazy) for mapper in Base.registry.mappers for rel in mapper.relationships
    ]
    assert len(relationships) == 31
    for model_name, rel_key, lazy_mode in relationships:
        assert lazy_mode == "raise", f"{model_name}.{rel_key} must use lazy='raise', got {lazy_mode!r}"


def test_all_datetime_columns_use_utc_normalization():
    configure_mappers()
    assert isinstance(Base.type_annotation_map[datetime], UTCDateTime)

    datetime_columns = {
        f"{table.name}.{column.name}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, DateTime | UTCDateTime)
    }
    assert datetime_columns == {
        "classicrank_characters.last_checked",
        "classicrank_characters.level_updated",
        "classicrank_characters.source_as_of",
        "classicrank_characters.fetched_at",
        "classicrank_characters.created_at",
        "classicrank_characters.updated_at",
        "classicrank_character_daily_history.recorded_at",
        "classicrank_guilds.source_updated_at",
        "classicrank_guilds.fetched_at",
        "classicrank_guilds.created_at",
        "classicrank_guilds.updated_at",
        "classicrank_guild_roster_members.joined_at",
        "classicrank_guild_roster_members.last_seen",
        "classicrank_guild_roster_snapshots.captured_at",
        "daily_levelup_posts.posted_at",
        "guild_roster_watch_posts.posted_at",
        "server_configs.created_at",
        "server_configs.updated_at",
        "server_config_roles.created_at",
        "server_daily_levelup_configs.created_at",
        "server_daily_levelup_configs.updated_at",
        "server_daily_levelup_roles.created_at",
        "server_guild_roster_watch_configs.created_at",
        "server_guild_roster_watch_configs.updated_at",
        "server_guild_roster_watch_guilds.created_at",
        "user_fame_totals.last_famed_at",
        "fame_transactions.timestamp",
        "fame_messages.created_at",
        "parties.created_at",
        "parties.updated_at",
        "party_leaders.promoted_at",
        "party_members.joined_at",
        "party_members.expires_at",
        "rotations.created_at",
        "rotations.horizon_end_utc",
        "rotations.started_at",
        "rotations.updated_at",
        "rotation_leaders.promoted_at",
        "rotation_members.joined_at",
        "rotation_teams.created_at",
        "rotation_teams.updated_at",
        "rotation_slots.created_at",
        "rotation_slots.updated_at",
        "rotation_slot_priorities.added_at",
        "rotation_blocks.block_start_utc",
        "rotation_blocks.created_at",
        "rotation_blocks.updated_at",
        "rotation_checkins.created_at",
        "rotation_checkins.deadline_at",
        "rotation_checkins.pinged_at",
        "rotation_checkins.resolved_at",
        "rotation_checkins.shift_end_utc",
        "rotation_checkins.shift_start_utc",
        "rotation_checkins.updated_at",
        "rotation_fill_requests.created_at",
        "rotation_fill_requests.current_target_block_utc",
        "rotation_fill_requests.gap_end_utc",
        "rotation_fill_requests.gap_start_utc",
        "rotation_fill_requests.next_ping_at",
        "rotation_fill_requests.updated_at",
        "rotation_opt_outs.block_start_utc",
        "rotation_opt_outs.created_at",
        "rotation_playtime_sessions.created_at",
        "rotation_playtime_sessions.ended_at",
        "rotation_playtime_sessions.started_at",
        "rotation_playtime_totals.updated_at",
        "user_timeouts.expires_at",
        "user_timeouts.created_at",
        "user_characters.created_at",
        "user_settings.created_at",
        "user_settings.updated_at",
        "user_availability_profiles.created_at",
        "user_availability_profiles.updated_at",
        "usage_daily_counters.updated_at",
        "usage_daily_actors.first_seen_at",
        "usage_daily_actors.last_seen_at",
        "usage_daily_snapshots.captured_at",
    }
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, DateTime | UTCDateTime):
                assert isinstance(column.type, UTCDateTime), (
                    f"{table.name}.{column.name} must use UTCDateTime, got {type(column.type).__name__}"
                )

    dialect = postgresql.dialect()
    utc_type = UTCDateTime()
    bind_proc = utc_type.bind_processor(dialect)
    result_proc = utc_type.result_processor(dialect, None)
    assert bind_proc is not None
    assert result_proc is not None

    naive_dt = datetime(2026, 12, 7, 12, 30, 0)
    pst_dt = datetime(2026, 12, 7, 4, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected_utc = datetime(2026, 12, 7, 12, 30, 0, tzinfo=UTC)

    assert ensure_utc_datetime(naive_dt) == expected_utc
    assert bind_proc(naive_dt) == expected_utc
    assert bind_proc(pst_dt) == expected_utc
    assert bind_proc(expected_utc) == expected_utc
    assert bind_proc(None) is None

    assert result_proc(pst_dt) == expected_utc
    assert result_proc(naive_dt) == expected_utc
    assert result_proc(None) is None

    bad_bind_values: tuple[Any, ...] = (
        date(2026, 12, 7),
        time(12, 0),
        timedelta(minutes=5),
        "2026-12-07T12:00:00Z",
    )
    for bad_bind in bad_bind_values:
        with pytest.raises(TypeError, match="Expected datetime or None"):
            bind_proc(bad_bind)

    # Verify Core insert and query predicate compilation run bind-time UTC normalization
    insert_stmt = insert(UserTimeout).values(
        server_id=111,
        user_id=333,
        moderator_id=222,
        expires_at=naive_dt,
    )
    compiled_insert = insert_stmt.compile(dialect=dialect)
    expires_param = compiled_insert.params["expires_at"]
    expires_bind_proc = UserTimeout.expires_at.type.bind_processor(dialect)
    assert expires_bind_proc is not None
    expires_bound = expires_bind_proc(expires_param)
    assert expires_bound == expected_utc
    assert expires_bound is not None
    assert expires_bound.tzinfo == UTC

    literal_query = (
        select(UserTimeout)
        .where(UserTimeout.expires_at > pst_dt)
        .compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "2026-12-07 12:30:00+00:00" in str(literal_query)


def test_data_layer_is_fully_encapsulated_from_other_layers():
    data_root = Path(__file__).resolve().parents[2] / "data"
    py_files = sorted(data_root.rglob("*.py"))
    assert len(py_files) > 0

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports forbidden module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".", maxsplit=1)[0]
                assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports forbidden module {node.module!r}"
