from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.metrics.constants import MetricName
from data.party.constants import PartyAccess, PartyKind
from data.party.models import PartyLeader
from data.rotation.constants import ROTATION_DEFAULT_TEAM_NAME
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation import rotations as rotation_rotations
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.rotations import (
    build_rotation_summary,
    create_server_rotation,
    delete_server_rotation,
    edit_server_rotation,
    load_rotation_autocomplete_candidates,
    load_rotation_info_card,
    load_server_rotations_page,
    prepare_rotation_delete,
    prepare_rotation_edit,
    update_rotation_channel,
)
from services.rotation.types import CreateRotationInput, EditRotationInput, RotationRef
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    CHANNEL_ID_1,
    CHANNEL_ID_2,
    CHANNEL_ID_3,
    DIVIDER_ROLE_ID,
    GUILD_ID,
    LEADER_ID,
    USER_2_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    make_thread_channel,
    patch_rotation_data_layer,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_create_server_rotation_lifecycle_and_non_mentionable_role(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore(party_divider_role_id=DIVIDER_ROLE_ID)
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    metric_mock = MagicMock()
    monkeypatch.setattr(rotation_rotations, "increment_metric", metric_mock)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,), display_name="AdminUser")
    non_admin = make_member(user_id=USER_2_ID, role_ids=(), display_name="RegularUser")
    channel = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, non_admin], channels=[channel])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    with pytest.raises(AdminPermissionError):
        await create_server_rotation(
            ctx=ctx,
            creator=non_admin,
            channel=channel,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )

    result = await create_server_rotation(
        ctx=ctx,
        creator=admin,
        channel=channel,
        data=CreateRotationInput(
            name="  Henesys   Map ",
            alias=" HENE ",
            access=PartyAccess.PUBLIC,
            description="  24/7 map hold ",
        ),
    )

    rot = result.rotation
    assert result.role_warnings == ()
    assert rot.party.name == "Henesys Map"
    assert rot.party.alias == "hene"
    assert rot.party.description == "24/7 map hold"
    assert rot.party.channel_id == CHANNEL_ID_1
    assert rot.party.leader_ids == [ADMIN_ID]
    assert rot.party.members == []
    assert [team.name for team in rot.teams] == [ROTATION_DEFAULT_TEAM_NAME]
    assert rot.party.role_id is not None

    guild.create_role.assert_awaited_once()
    create_kwargs = guild.create_role.await_args.kwargs
    assert create_kwargs["name"] == "Rotation-hene"
    assert create_kwargs["mentionable"] is False
    guild.edit_role_positions.assert_awaited_once()
    # Creator is initial leader, NOT automatically added to the roster or assigned the role.
    admin.add_roles.assert_not_awaited()
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_CREATED

    # Duplicate alias is rejected.
    channel_2 = make_text_channel(channel_id=CHANNEL_ID_2, guild_id=GUILD_ID)
    with pytest.raises(RotationError) as dup_err:
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=channel_2,
            data=CreateRotationInput(name="Other", alias="hene"),
        )
    assert dup_err.value.code == RotationErrorCode.ALREADY_EXISTS

    # Channel already bound to a rotation or standard party is rejected with conflict details.
    with pytest.raises(RotationError) as bound_err:
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=channel,
            data=CreateRotationInput(name="Other", alias="other"),
        )
    assert bound_err.value.code == RotationErrorCode.CHANNEL_ALREADY_BOUND
    assert bound_err.value.context.conflict_alias == "hene"
    assert bound_err.value.context.conflict_party_kind is PartyKind.ROTATION

    store.add_standard_party(server_id=GUILD_ID, alias="std1", channel_id=CHANNEL_ID_3)
    channel_3 = make_text_channel(channel_id=CHANNEL_ID_3, guild_id=GUILD_ID)
    with pytest.raises(RotationError) as std_err:
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=channel_3,
            data=CreateRotationInput(name="Third", alias="third"),
        )
    assert std_err.value.code == RotationErrorCode.CHANNEL_ALREADY_BOUND
    assert std_err.value.context.conflict_alias == "std1"
    assert std_err.value.context.conflict_party_kind is PartyKind.STANDARD


async def test_create_server_rotation_rolls_back_discord_role_on_save_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    channel = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin], channels=[channel])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    monkeypatch.setattr(rotation_rotations, "update_rotation", AsyncMock(side_effect=RuntimeError("db fail")))

    with pytest.raises(RuntimeError, match="db fail"):
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=channel,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )

    created_role = guild.get_role(777000000000000001)
    assert created_role is not None
    created_role.delete.assert_awaited_once()


async def test_edit_server_rotation_permissions_and_role_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    leader = make_member(user_id=LEADER_ID, role_ids=())
    outsider = make_member(user_id=USER_2_ID, role_ids=())
    channel = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, leader, outsider], channels=[channel])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    created = (
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=channel,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )
    ).rotation
    created.party.leaders.clear()
    store.rotations[created.id].party.leaders.clear()

    with pytest.raises(RotationError) as denied_err:
        await prepare_rotation_edit(ctx=ctx, actor=outsider, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert denied_err.value.code == RotationErrorCode.PERMISSION_DENIED
    assert denied_err.value.context.is_leaderless is True

    # Promote leader in-memory and test edit + role rename.
    store.rotations[created.id].party.leaders.append(
        PartyLeader(party_id=created.id, user_id=LEADER_ID, promoted_at=NOW, sort_order=1)
    )
    edit_ctx = await prepare_rotation_edit(ctx=ctx, actor=leader, rotation=RotationRef.by_channel(CHANNEL_ID_1))
    assert edit_ctx.rotation.id == created.id

    edited = await edit_server_rotation(
        ctx=ctx,
        actor=leader,
        rotation_id=created.id,
        changes=EditRotationInput(name="Leafre", alias="leafre", access=PartyAccess.PRIVATE),
    )
    assert edited.previous.party.alias == "hene"
    assert edited.rotation.party.alias == "leafre"
    assert edited.rotation.party.access == PartyAccess.PRIVATE

    role = guild.get_role(created.party.role_id)
    assert role is not None
    role.edit.assert_awaited_once()
    edit_kwargs = role.edit.await_args.kwargs
    assert edit_kwargs["name"] == "Rotation-leafre"
    assert edit_kwargs["mentionable"] is False


async def test_update_rotation_channel_admin_only_and_archived_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    leader = make_member(user_id=LEADER_ID, role_ids=())
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    archived_thread = make_thread_channel(
        channel_id=CHANNEL_ID_2,
        guild_id=GUILD_ID,
        archived=True,
        locked=False,
    )
    guild = make_guild_with_roles(members=[admin, leader], channels=[ch1])
    bot = MagicMock(spec=discord.Client)
    bot.fetch_channel = AsyncMock(return_value=archived_thread)
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, bot=bot, curr_time=NOW)

    created = (
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=ch1,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )
    ).rotation
    store.rotations[created.id].party.leaders.append(
        PartyLeader(party_id=created.id, user_id=LEADER_ID, promoted_at=NOW, sort_order=1)
    )

    with pytest.raises(AdminPermissionError):
        await update_rotation_channel(
            ctx=ctx,
            actor=leader,
            rotation=RotationRef.by_alias("hene"),
            channel=archived_thread,
        )

    noop = await update_rotation_channel(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        channel=ch1,
    )
    assert noop.changed is False

    app_thread = SimpleNamespace(
        id=CHANNEL_ID_2,
        guild_id=GUILD_ID,
        type=discord.ChannelType.public_thread,
        resolve=lambda: None,
    )
    moved = await update_rotation_channel(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_alias("hene"),
        channel=app_thread,
    )
    assert moved.changed is True
    assert moved.previous_channel_id == CHANNEL_ID_1
    assert moved.rotation.party.channel_id == CHANNEL_ID_2
    bot.fetch_channel.assert_awaited_once_with(CHANNEL_ID_2)


async def test_delete_server_rotation_and_read_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)
    metric_mock = MagicMock()
    monkeypatch.setattr(rotation_rotations, "increment_metric", metric_mock)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,), display_name="AdminUser")
    user = make_member(user_id=USER_2_ID, role_ids=(), display_name="RegularUser")
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, user], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    created = (
        await create_server_rotation(
            ctx=ctx,
            creator=admin,
            channel=ch1,
            data=CreateRotationInput(name="Henesys", alias="hene"),
        )
    ).rotation

    summary = build_rotation_summary(rotation=created)
    assert summary.team_count == 1
    assert summary.channel_id == CHANNEL_ID_1

    page_data = await load_server_rotations_page(ctx=ctx)
    assert page_data.page.total_count == 1
    assert page_data.page.entries[0].alias == "hene"

    card = await load_rotation_info_card(ctx=ctx, rotation=RotationRef.by_alias("hene"), viewer_id=USER_2_ID)
    assert card.summary.alias == "hene"
    assert card.display_names[str(ADMIN_ID)] == "AdminUser"

    assert len(await load_rotation_autocomplete_candidates(ctx=ctx, user=user, scope="all")) == 1
    assert await load_rotation_autocomplete_candidates(ctx=ctx, user=user, scope="admin") == []
    assert len(await load_rotation_autocomplete_candidates(ctx=ctx, user=admin, scope="admin")) == 1

    with pytest.raises(AdminPermissionError):
        await prepare_rotation_delete(ctx=ctx, actor=user, rotation=RotationRef.by_alias("hene"))

    del_ctx = await prepare_rotation_delete(ctx=ctx, actor=admin, rotation=RotationRef.by_alias("hene"))
    assert del_ctx.rotation.id == created.id

    deleted = await delete_server_rotation(ctx=ctx, actor=admin, rotation=RotationRef.by_alias("hene"))
    assert deleted.rotation.id == created.id
    role = guild.get_role(created.party.role_id)
    assert role is not None
    role.delete.assert_awaited_once()
    assert metric_mock.call_args.kwargs["metric_key"] == MetricName.ROTATION_DELETED
