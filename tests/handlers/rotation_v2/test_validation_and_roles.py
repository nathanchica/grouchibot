"""Unit tests for `handlers.rotation_v2.validation` and `handlers.rotation_v2.roles`."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from handlers.rotation_v2 import roles as roles_mod
from handlers.rotation_v2 import validation as validation_mod
from handlers.rotation_v2.roles import (
    cleanup_deleted_rotation_role,
    make_on_created_role_setup,
    make_on_edited_role_sync,
    make_on_members_added_role_sync,
    setup_created_rotation_role,
    sync_edited_rotation_role,
)
from handlers.rotation_v2.validation import (
    DISCORD_MISSING_ACCESS_CODE,
    DISCORD_MISSING_PERMISSIONS_CODE,
    DISCORD_THREAD_LOCKED_CODE,
    DISCORD_UNKNOWN_CHANNEL_CODE,
    RotationDiscordValidationError,
    classify_channel_stop_reason,
    resolve_rotation_channel,
    validate_rotation_bound_channel_precheck,
    validate_rotation_channel,
    validate_rotation_create_precheck,
    validate_rotation_member_target,
)
from services.errors import AdminPermissionError
from services.party.roles import PartyRoleCreateResult
from services.rotation_v2.constants import ROTATION_ROLE_NAME_PREFIX, RotationStopReason
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.members import AddMembersResult
from services.rotation_v2.rotations import (
    CreateRotationResult,
    DeleteRotationResult,
    EditRotationResult,
)
from tests.handlers.rotation_v2.helpers import make_binding, make_http_exception, make_rotation, make_team
from utils.discord import GuildChannelResolution, GuildChannelStatus


def _text_channel(*, channel_id: int = 200, guild_id: int = 100, locked: bool = False) -> MagicMock:
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.guild = SimpleNamespace(id=guild_id)
    ch.type = discord.ChannelType.text
    ch.locked = locked
    ch.permissions_for = MagicMock(
        return_value=discord.Permissions(view_channel=True, send_messages=True, send_messages_in_threads=True)
    )
    return ch


def test_validate_rotation_channel_checks_type_guild_lock_and_perms() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.me = MagicMock()

    valid = _text_channel()
    assert validate_rotation_channel(channel=valid, guild_id=100, guild=guild) == 200

    # Wrong guild
    with pytest.raises(RotationDiscordValidationError):
        validate_rotation_channel(channel=_text_channel(guild_id=999), guild_id=100, guild=guild)

    # Voice channel rejected
    voice = _text_channel()
    voice.type = discord.ChannelType.voice
    with pytest.raises(RotationDiscordValidationError):
        validate_rotation_channel(channel=voice, guild_id=100, guild=guild)

    # Locked thread rejected
    locked_thread = MagicMock(spec=discord.Thread)
    locked_thread.id = 201
    locked_thread.guild = SimpleNamespace(id=100)
    locked_thread.type = discord.ChannelType.public_thread
    locked_thread.locked = True
    with pytest.raises(RotationDiscordValidationError, match="locked"):
        validate_rotation_channel(channel=locked_thread, guild_id=100, guild=guild)

    # Missing send permissions rejected
    no_send = _text_channel()
    no_send.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=False)
    with pytest.raises(RotationDiscordValidationError, match="Send Messages"):
        validate_rotation_channel(channel=no_send, guild_id=100, guild=guild)


async def test_resolve_rotation_channel_maps_discord_errors() -> None:
    with (
        patch.object(
            validation_mod,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(channel_id=200, status=GuildChannelStatus.NOT_FOUND, channel=None)
            ),
        ),
        pytest.raises(RotationDiscordValidationError, match="no longer exists"),
    ):
        await resolve_rotation_channel(bot=None, guild=None, guild_id=100, channel_id=200)

    with (
        patch.object(
            validation_mod,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(channel_id=200, status=GuildChannelStatus.FORBIDDEN, channel=None)
            ),
        ),
        pytest.raises(RotationDiscordValidationError, match="View Channel"),
    ):
        await resolve_rotation_channel(bot=None, guild=None, guild_id=100, channel_id=200)

    with (
        patch.object(
            validation_mod,
            "resolve_guild_channel",
            new=AsyncMock(
                return_value=GuildChannelResolution(
                    channel_id=200,
                    status=GuildChannelStatus.HTTP_ERROR,
                    channel=None,
                    error=make_http_exception(code=DISCORD_THREAD_LOCKED_CODE, status=400),
                )
            ),
        ),
        pytest.raises(RotationDiscordValidationError, match="locked"),
    ):
        await resolve_rotation_channel(bot=None, guild=None, guild_id=100, channel_id=200)


def test_prechecks_and_member_target_and_stop_reason_classification() -> None:
    rot = make_rotation(status=RotationStatus.RUNNING)
    cache = RotationChannelCache()
    cache.put_server_bindings(server_id=100, bindings=(make_binding(rotation=rot),))

    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.me = MagicMock()
    actor = MagicMock(spec=discord.Member)
    actor.id = 1
    actor.roles = []
    actor.guild_permissions = discord.Permissions(administrator=False)

    # Cached config rejects non-admin synchronously before modal.
    with (
        patch.object(
            validation_mod,
            "peek_cached_server_config",
            return_value=SimpleNamespace(admin_role_ids=frozenset()),
        ),
        pytest.raises(AdminPermissionError),
    ):
        validate_rotation_create_precheck(
            guild_id=100,
            actor=actor,
            channel=_text_channel(),
            guild=guild,
            channel_cache=cache,
        )

    # Admin hits already-bound error.
    actor.guild_permissions = discord.Permissions(administrator=True)
    with (
        patch.object(
            validation_mod,
            "peek_cached_server_config",
            return_value=SimpleNamespace(admin_role_ids=frozenset()),
        ),
        pytest.raises(RotationV2ServiceError) as exc_bound,
    ):
        validate_rotation_create_precheck(
            guild_id=100,
            actor=actor,
            channel=_text_channel(channel_id=200),
            guild=guild,
            channel_cache=cache,
        )
    assert exc_bound.value.code is RotationV2ErrorCode.CHANNEL_ALREADY_BOUND

    # Bound channel precheck returns binding on hit and raises on unbound cached channel.
    assert (
        validate_rotation_bound_channel_precheck(
            guild_id=100,
            channel_id=200,
            action="member_add",
            channel_cache=cache,
        )
        is not None
    )
    with pytest.raises(RotationV2ServiceError) as exc_unbound:
        validate_rotation_bound_channel_precheck(
            guild_id=100,
            channel_id=999,
            action="member_add",
            channel_cache=cache,
        )
    assert exc_unbound.value.code is RotationV2ErrorCode.CHANNEL_NOT_BOUND

    # Member target validation rejects bots and non-members.
    bot_member = MagicMock(spec=discord.Member)
    bot_member.bot = True
    bot_member.system = False
    bot_member.guild = SimpleNamespace(id=100)
    with pytest.raises(RotationDiscordValidationError, match="bots or system accounts"):
        validate_rotation_member_target(target=bot_member, guild_id=100, action="promote")

    with pytest.raises(RotationDiscordValidationError, match="not currently a member"):
        validate_rotation_member_target(target=SimpleNamespace(id=5), guild_id=100, action="promote")

    missing_guild_member = MagicMock(spec=discord.Member)
    missing_guild_member.bot = False
    missing_guild_member.system = False
    missing_guild_member.guild = None
    with pytest.raises(RotationDiscordValidationError, match="not currently a member"):
        validate_rotation_member_target(target=missing_guild_member, guild_id=100, action="promote")

    assert classify_channel_stop_reason(error=make_http_exception(code=DISCORD_UNKNOWN_CHANNEL_CODE, status=404)) is (
        RotationStopReason.CHANNEL_DELETED
    )
    assert classify_channel_stop_reason(error=make_http_exception(code=DISCORD_THREAD_LOCKED_CODE, status=400)) is (
        RotationStopReason.CHANNEL_LOCKED
    )
    assert classify_channel_stop_reason(error=make_http_exception(code=DISCORD_MISSING_ACCESS_CODE, status=403)) is (
        RotationStopReason.MISSING_PERMISSIONS
    )
    assert (
        classify_channel_stop_reason(error=make_http_exception(code=DISCORD_MISSING_PERMISSIONS_CODE, status=403))
        is RotationStopReason.MISSING_PERMISSIONS
    )
    assert classify_channel_stop_reason(error=make_http_exception(code=50000, status=500)) is None


async def test_role_setup_rolls_back_orphan_role_on_db_failure() -> None:
    rot = make_rotation(role_id=None)
    team = make_team(rotation_id=rot.id)
    create_res = CreateRotationResult(
        rotation=rot,
        default_team=team,
        leader_ids=(1,),
        effect_result=EffectDispatchResult(),
    )
    guild = MagicMock(spec=discord.Guild)
    created_role = MagicMock(id=555)

    create_party_mock = AsyncMock(return_value=PartyRoleCreateResult(role_id=555, role=created_role, warnings=()))
    delete_party_mock = AsyncMock(return_value=())
    set_role_mock = AsyncMock(side_effect=RuntimeError("db boom"))

    with (
        patch.object(
            roles_mod, "get_server_config", new=AsyncMock(return_value=SimpleNamespace(party_divider_role_id=9))
        ),
        patch.object(roles_mod, "create_party_role", new=create_party_mock),
        patch.object(roles_mod, "set_rotation_role_id", new=set_role_mock),
        patch.object(roles_mod, "delete_party_role", new=delete_party_mock),
    ):
        warnings = await setup_created_rotation_role(guild=guild, result=create_res)

    assert warnings == ("role_create_failed",)
    create_party_mock.assert_awaited_once()
    assert create_party_mock.await_args is not None
    assert create_party_mock.await_args.kwargs["role_prefix"] == ROTATION_ROLE_NAME_PREFIX
    assert create_party_mock.await_args.kwargs["mentionable"] is False
    delete_party_mock.assert_awaited_once()


async def test_role_sync_and_callback_adapters() -> None:
    prev_rot = make_rotation(alias="old", role_id=300)
    new_rot = make_rotation(rotation_id=prev_rot.id, alias="new", role_id=300)
    guild = MagicMock(spec=discord.Guild)
    interaction = MagicMock(spec=discord.Interaction, guild=guild)

    rename_mock = AsyncMock(return_value=())
    delete_mock = AsyncMock(return_value=())
    assign_mock = AsyncMock(return_value=())
    set_role_mock = AsyncMock(return_value=new_rot)

    def _make_uow_factory(record: object):
        uow = MagicMock()
        uow.rotations = SimpleNamespace(get=AsyncMock(return_value=record))
        uow.__aenter__ = AsyncMock(return_value=uow)
        uow.__aexit__ = AsyncMock(return_value=None)
        return lambda: uow

    with (
        patch.object(roles_mod, "rename_party_role", new=rename_mock),
        patch.object(roles_mod, "delete_party_role", new=delete_mock),
        patch.object(roles_mod, "assign_party_role_to_members", new=assign_mock),
        patch.object(roles_mod, "create_party_role", new=AsyncMock(return_value=PartyRoleCreateResult(role_id=300))),
        patch.object(roles_mod, "set_rotation_role_id", new=set_role_mock),
        patch.object(
            roles_mod, "get_server_config", new=AsyncMock(return_value=SimpleNamespace(party_divider_role_id=None))
        ),
    ):
        edit_res = EditRotationResult(
            previous=prev_rot,
            rotation=new_rot,
            changed=True,
            alias_changed=True,
            effect_result=EffectDispatchResult(),
        )
        uow_factory = _make_uow_factory(new_rot)
        assert await sync_edited_rotation_role(guild=guild, result=edit_res, uow_factory=uow_factory) == ()
        assert await make_on_edited_role_sync(uow_factory=uow_factory)(interaction, edit_res) == ()
        assert rename_mock.await_args is not None
        assert rename_mock.await_args.kwargs["mentionable"] is False
        assert rename_mock.await_args.kwargs["new_alias"] == "new"

        del_res = DeleteRotationResult(
            rotation=new_rot,
            closed_sessions=(),
            effect_result=EffectDispatchResult(),
        )
        assert await cleanup_deleted_rotation_role(guild=guild, result=del_res) == ()
        delete_mock.assert_awaited_once()

        add_res = AddMembersResult(
            rotation=new_rot,
            added_user_ids=(42,),
            already_member_user_ids=(),
            ineligible_members=(),
            active_character_names={},
        )
        assert await make_on_members_added_role_sync()(interaction, add_res) == ()
        assign_mock.assert_awaited_once()

        create_cb = make_on_created_role_setup()
        create_res = CreateRotationResult(
            rotation=new_rot,
            default_team=make_team(rotation_id=new_rot.id),
            leader_ids=(1,),
            effect_result=EffectDispatchResult(),
        )
        assert await create_cb(interaction, create_res) == ()
        set_role_mock.assert_awaited_once()


async def test_concurrent_role_renames_serialize_and_reload_persisted_alias() -> None:
    rot_v1 = make_rotation(alias="alpha", role_id=300)
    rot_v2 = make_rotation(rotation_id=rot_v1.id, alias="beta", role_id=300)
    rot_v3 = make_rotation(rotation_id=rot_v1.id, alias="gamma", role_id=300)
    guild = MagicMock(spec=discord.Guild)

    edit_old = EditRotationResult(
        previous=rot_v1,
        rotation=rot_v2,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )
    edit_new = EditRotationResult(
        previous=rot_v2,
        rotation=rot_v3,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    in_flight = 0
    max_in_flight = 0
    applied_aliases: list[str] = []

    async def _fake_rename(**kwargs: object) -> tuple[()]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        alias = str(kwargs["new_alias"])
        if not first_started.is_set():
            first_started.set()
            await release_first.wait()
        applied_aliases.append(alias)
        in_flight -= 1
        return ()

    uow = MagicMock()
    uow.rotations = SimpleNamespace(get=AsyncMock(return_value=rot_v3))
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)

    with patch.object(roles_mod, "rename_party_role", side_effect=_fake_rename):
        task_old = asyncio.create_task(sync_edited_rotation_role(guild=guild, result=edit_old, uow_factory=lambda: uow))
        await first_started.wait()
        task_new = asyncio.create_task(sync_edited_rotation_role(guild=guild, result=edit_new, uow_factory=lambda: uow))
        await asyncio.sleep(0)
        assert uow.rotations.get.await_count == 1
        release_first.set()
        results = await asyncio.gather(task_old, task_new)

    assert results == [(), ()]
    assert max_in_flight == 1
    assert applied_aliases == ["gamma", "gamma"]
    assert uow.rotations.get.await_count == 2


async def test_sync_edited_rotation_role_handles_missing_role_and_reload_failure() -> None:
    prev_rot = make_rotation(alias="old", role_id=None)
    new_rot = make_rotation(rotation_id=prev_rot.id, alias="new", role_id=None)
    persisted_with_role = make_rotation(rotation_id=prev_rot.id, alias="new", role_id=444)
    guild = MagicMock(spec=discord.Guild)
    edit_res = EditRotationResult(
        previous=prev_rot,
        rotation=new_rot,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )

    def _uow_for(get_mock: AsyncMock):
        uow = MagicMock()
        uow.rotations = SimpleNamespace(get=get_mock)
        uow.__aenter__ = AsyncMock(return_value=uow)
        uow.__aexit__ = AsyncMock(return_value=None)
        return lambda: uow

    rename_mock = AsyncMock(return_value=())
    with patch.object(roles_mod, "rename_party_role", new=rename_mock):
        # Deleted rotation skips rename.
        assert (
            await sync_edited_rotation_role(
                guild=guild,
                result=edit_res,
                uow_factory=_uow_for(AsyncMock(return_value=None)),
            )
            == ()
        )
        # Rotation without role_id skips rename.
        assert (
            await sync_edited_rotation_role(
                guild=guild,
                result=edit_res,
                uow_factory=_uow_for(AsyncMock(return_value=new_rot)),
            )
            == ()
        )
        rename_mock.assert_not_awaited()

        # DB reload error returns role_rename_failed without crashing.
        assert await sync_edited_rotation_role(
            guild=guild,
            result=edit_res,
            uow_factory=_uow_for(AsyncMock(side_effect=RuntimeError("db down"))),
        ) == ("role_rename_failed",)
        rename_mock.assert_not_awaited()

        # Even if snapshot lacked role_id, reloaded record with role_id triggers rename.
        assert (
            await sync_edited_rotation_role(
                guild=guild,
                result=edit_res,
                uow_factory=_uow_for(AsyncMock(return_value=persisted_with_role)),
            )
            == ()
        )
        rename_mock.assert_awaited_once()
        assert rename_mock.await_args is not None
        assert rename_mock.await_args.kwargs["role_id"] == 444


async def test_delete_and_edit_role_sync_serialize_on_same_lock() -> None:
    rot = make_rotation(alias="old", role_id=300)
    edited = make_rotation(rotation_id=rot.id, alias="new", role_id=300)
    guild = MagicMock(spec=discord.Guild)

    delete_started = asyncio.Event()
    release_delete = asyncio.Event()
    deleted = False

    async def _fake_delete(**_kwargs: object) -> tuple[()]:
        nonlocal deleted
        delete_started.set()
        await release_delete.wait()
        deleted = True
        return ()

    async def _fake_get(_payload: object):
        return None if deleted else edited

    uow = MagicMock()
    uow.rotations = SimpleNamespace(get=AsyncMock(side_effect=_fake_get))
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)

    rename_mock = AsyncMock(return_value=())
    del_res = DeleteRotationResult(rotation=rot, closed_sessions=(), effect_result=EffectDispatchResult())
    edit_res = EditRotationResult(
        previous=rot,
        rotation=edited,
        changed=True,
        alias_changed=True,
        effect_result=EffectDispatchResult(),
    )

    with (
        patch.object(roles_mod, "delete_party_role", side_effect=_fake_delete),
        patch.object(roles_mod, "rename_party_role", new=rename_mock),
    ):
        delete_task = asyncio.create_task(cleanup_deleted_rotation_role(guild=guild, result=del_res))
        await delete_started.wait()
        edit_task = asyncio.create_task(
            sync_edited_rotation_role(guild=guild, result=edit_res, uow_factory=lambda: uow)
        )
        await asyncio.sleep(0)
        assert uow.rotations.get.await_count == 0
        release_delete.set()
        assert await asyncio.gather(delete_task, edit_task) == [(), ()]

    rename_mock.assert_not_awaited()


async def test_setup_created_rotation_role_reconciles_concurrent_alias_change() -> None:
    created_rot = make_rotation(alias="old", role_id=None)
    renamed_rot = make_rotation(rotation_id=created_rot.id, alias="new", role_id=555)
    create_res = CreateRotationResult(
        rotation=created_rot,
        default_team=make_team(rotation_id=created_rot.id),
        leader_ids=(1,),
        effect_result=EffectDispatchResult(),
    )
    guild = MagicMock(spec=discord.Guild)
    rename_mock = AsyncMock(return_value=("role_rename_failed",))

    with (
        patch.object(
            roles_mod, "get_server_config", new=AsyncMock(return_value=SimpleNamespace(party_divider_role_id=None))
        ),
        patch.object(
            roles_mod,
            "create_party_role",
            new=AsyncMock(return_value=PartyRoleCreateResult(role_id=555, warnings=("role_position_failed",))),
        ),
        patch.object(roles_mod, "set_rotation_role_id", new=AsyncMock(return_value=renamed_rot)),
        patch.object(roles_mod, "rename_party_role", new=rename_mock),
    ):
        warnings = await setup_created_rotation_role(guild=guild, result=create_res)

    assert warnings == ("role_position_failed", "role_rename_failed")
    rename_mock.assert_awaited_once()
    assert rename_mock.await_args is not None
    assert rename_mock.await_args.kwargs["role_id"] == 555
    assert rename_mock.await_args.kwargs["new_alias"] == "new"
    assert rename_mock.await_args.kwargs["mentionable"] is False
