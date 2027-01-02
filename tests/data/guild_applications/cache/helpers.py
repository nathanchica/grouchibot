"""Shared builders for guild applications cache unit tests."""

from datetime import UTC, datetime

from data.guild_applications.cache.index_common import (
    TrackedApplicationIndexRow,
    TrackedApplicationThread,
)
from data.guild_applications.models import (
    ServerApplicationConfig,
    ServerApplicationGuild,
    ServerApplicationGuildQuestion,
    ServerApplicationGuildRole,
)
from domain.guild_applications.constants import GuildApplicationRoleAction


def make_config(
    *,
    server_id: int = 100,
    landing_channel_id: int | None = 500,
    waitlist_status_channel_id: int | None = None,
    waitlist_status_message_id: int | None = None,
    waitlist_role_id: int | None = None,
    guilds: list[ServerApplicationGuild] | None = None,
) -> ServerApplicationConfig:
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    return ServerApplicationConfig(
        server_id=server_id,
        landing_channel_id=landing_channel_id,
        waitlist_status_channel_id=waitlist_status_channel_id,
        waitlist_status_message_id=waitlist_status_message_id,
        waitlist_role_id=waitlist_role_id,
        created_at=now,
        updated_at=now,
        guilds=guilds if guilds is not None else [],
    )


def make_guild(
    *,
    guild_config_id: int = 1,
    server_id: int = 100,
    world: str = "windia",
    normalized_guild_name: str = "hive",
    guild_name: str = "Hive",
    description: str | None = "Friendly guild",
    role_ids: tuple[int, ...] = (901,),
    prompts: tuple[str, ...] = ("Why join?",),
) -> ServerApplicationGuild:
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    return ServerApplicationGuild(
        id=guild_config_id,
        server_id=server_id,
        world=world,
        normalized_guild_name=normalized_guild_name,
        guild_name=guild_name,
        description=description,
        created_at=now,
        updated_at=now,
        roles=[
            ServerApplicationGuildRole(
                guild_config_id=guild_config_id,
                action_kind=GuildApplicationRoleAction.ACCEPT_ADD,
                role_id=role_id,
                sort_order=idx,
                created_at=now,
            )
            for idx, role_id in enumerate(role_ids)
        ],
        questions=[
            ServerApplicationGuildQuestion(
                id=100 + idx,
                guild_config_id=guild_config_id,
                position=idx + 1,
                prompt=prompt,
                created_at=now,
                updated_at=now,
            )
            for idx, prompt in enumerate(prompts)
        ],
    )


def make_thread(
    *,
    thread_id: int = 700,
    server_id: int = 100,
    application_id: int = 10,
    applicant_user_id: int = 200,
) -> TrackedApplicationThread:
    return TrackedApplicationThread(
        thread_id=thread_id,
        server_id=server_id,
        application_id=application_id,
        applicant_user_id=applicant_user_id,
    )


def make_index_row(
    *,
    application_id: int = 10,
    server_id: int = 100,
    applicant_user_id: int = 200,
    thread_id: int | None = 700,
) -> TrackedApplicationIndexRow:
    return TrackedApplicationIndexRow(
        application_id=application_id,
        server_id=server_id,
        applicant_user_id=applicant_user_id,
        thread_id=thread_id,
    )
