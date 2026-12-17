import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest
from discord.ext import commands

from data.party.constants import PartyKind
from data.rotation.constants import RotationStatus
from data.rotation.types import CachedChannelBinding
from data.server_config.constants import DEFAULT_EMBED_COLOR, ServerConfigRoleType
from data.server_config.models import ServerConfig, ServerConfigRole
from handlers.rotation.hooks import (
    handle_rotation_member_remove,
    handle_rotation_member_update,
    handle_rotation_raw_member_remove,
)
from services.context import GuildContext


def _make_bot(*, connect_db: bool = True) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.connect_db = connect_db
    return bot


def _make_role(role_id: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    return role


def _make_member(
    *,
    user_id: int | bool | None = 222,
    guild_id: int | bool | None = 111,
    role_ids: tuple[int, ...] = (10,),
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    member.roles = [_make_role(rid) for rid in role_ids]
    if guild_id is None:
        member.guild = None
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        member.guild = guild
    return member


def _make_raw_member_remove_payload(
    *,
    user_id: int | bool | None = 222,
    guild_id: int | bool | None = 111,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    payload = MagicMock(spec=discord.RawMemberRemoveEvent)
    payload.guild_id = guild_id
    user = MagicMock(spec=discord.User)
    user.id = user_id
    user.bot = bot
    user.system = system
    payload.user = user
    return payload


def _make_binding(
    *,
    server_id: int = 111,
    channel_id: int = 555,
    party_kind: PartyKind = PartyKind.ROTATION,
    rotation_status: RotationStatus | None = RotationStatus.RUNNING,
) -> CachedChannelBinding:
    return CachedChannelBinding(
        server_id=server_id,
        channel_id=channel_id,
        party_id=uuid4(),
        party_kind=party_kind,
        alias="rot",
        rotation_status=rotation_status,
    )


def _make_server_config(*, server_id: int = 111, blocked_role_ids: tuple[int, ...] = ()) -> ServerConfig:
    return ServerConfig(
        server_id=server_id,
        embed_color=DEFAULT_EMBED_COLOR,
        roles=[
            ServerConfigRole(
                server_id=server_id,
                role_id=role_id,
                role_type=ServerConfigRoleType.BLOCKED,
                sort_order=idx,
            )
            for idx, role_id in enumerate(blocked_role_ids)
        ],
    )


async def test_member_update_skips_fast_guards_with_zero_cache_or_db_calls() -> None:
    role_10 = _make_role(10)
    role_20 = _make_role(20)

    before = _make_member(role_ids=(10,))
    after = _make_member(role_ids=(10, 20))
    bot_no_db = _make_bot(connect_db=False)

    bot_member_before = _make_member(role_ids=(10,), bot=True)
    bot_member_after = _make_member(role_ids=(10, 20), bot=True)
    sys_member_before = _make_member(role_ids=(10,), system=True)
    sys_member_after = _make_member(role_ids=(10, 20), system=True)

    same_roles_before = _make_member()
    same_roles_after = _make_member()
    same_roles_before.roles = [role_10, role_20]
    same_roles_after.roles = [role_10, role_20]

    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings") as mock_peek_bindings,
        patch("handlers.rotation.hooks.peek_cached_server_config") as mock_peek_cfg,
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(bot=bot_no_db, before=before, after=after)
        await handle_rotation_member_update(bot=_make_bot(), before=bot_member_before, after=bot_member_after)
        await handle_rotation_member_update(bot=_make_bot(), before=sys_member_before, after=sys_member_after)
        await handle_rotation_member_update(bot=_make_bot(), before=same_roles_before, after=same_roles_after)
        for bad_guild_id in (None, 0, -1, True):
            await handle_rotation_member_update(
                bot=_make_bot(),
                before=before,
                after=_make_member(guild_id=bad_guild_id, role_ids=(10, 20)),
            )
        for bad_user_id in (None, 0, -5, False):
            await handle_rotation_member_update(
                bot=_make_bot(),
                before=before,
                after=_make_member(user_id=bad_user_id, role_ids=(10, 20)),
            )

    mock_peek_bindings.assert_not_called()
    mock_peek_cfg.assert_not_called()
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_not_called()


async def test_member_update_skips_when_warm_bindings_have_no_running_rotations_or_roles_reordered() -> None:
    bot = _make_bot()
    before = _make_member(role_ids=(10,))
    after = _make_member(role_ids=(10, 999))

    no_running_cases = [
        {},
        {555: _make_binding(party_kind=PartyKind.STANDARD, rotation_status=None)},
        {555: _make_binding(party_kind=PartyKind.ROTATION, rotation_status=RotationStatus.STOPPED)},
    ]

    for warm_bindings in no_running_cases:
        with (
            patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=warm_bindings),
            patch("handlers.rotation.hooks.peek_cached_server_config") as mock_peek_cfg,
            patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
            patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
        ):
            await handle_rotation_member_update(bot=bot, before=before, after=after)

        mock_peek_cfg.assert_not_called()
        mock_get_cfg.assert_not_awaited()
        mock_notify.assert_not_called()

    # Different role objects/order with identical role IDs also exits before config lookup.
    reordered_before = _make_member(role_ids=(10, 20))
    reordered_after = _make_member(role_ids=(20, 10))
    running_bindings = {555: _make_binding(rotation_status=RotationStatus.RUNNING)}

    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch("handlers.rotation.hooks.peek_cached_server_config") as mock_peek_cfg,
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(bot=bot, before=reordered_before, after=reordered_after)

    mock_peek_cfg.assert_not_called()
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_not_called()


async def test_member_update_warm_config_skips_unrelated_and_notifies_blocked_add_or_remove() -> None:
    bot = _make_bot()
    running_bindings = {555: _make_binding(rotation_status=RotationStatus.RUNNING)}

    # Warm config with empty blocked_role_ids performs zero DB queries and zero notifications.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch(
            "handlers.rotation.hooks.peek_cached_server_config",
            return_value=_make_server_config(blocked_role_ids=()),
        ),
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 20)),
        )
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_not_called()

    # Warm config with unrelated role change performs zero DB queries and zero notifications.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch(
            "handlers.rotation.hooks.peek_cached_server_config",
            return_value=_make_server_config(blocked_role_ids=(999,)),
        ),
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 20)),
        )
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_not_called()

    # Blocked role added (warm bindings) -> notifies with zero DB queries.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch(
            "handlers.rotation.hooks.peek_cached_server_config",
            return_value=_make_server_config(blocked_role_ids=(999,)),
        ),
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 999)),
        )
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_called_once_with(user_id=222, server_id=111)

    # Blocked role removed (cold bindings) -> notifies with zero DB queries when config is warm.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=None),
        patch(
            "handlers.rotation.hooks.peek_cached_server_config",
            return_value=_make_server_config(blocked_role_ids=(999,)),
        ),
        patch("handlers.rotation.hooks.get_cached_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10, 999)),
            after=_make_member(role_ids=(10,)),
        )
    mock_get_cfg.assert_not_awaited()
    mock_notify.assert_called_once_with(user_id=222, server_id=111)


async def test_member_update_cold_config_fallback_and_error_isolation() -> None:
    bot = _make_bot()
    running_bindings = {555: _make_binding(rotation_status=RotationStatus.RUNNING)}

    # Cold config fallback skips notification when changed roles do not overlap blocked_role_ids.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch("handlers.rotation.hooks.peek_cached_server_config", return_value=None),
        patch(
            "handlers.rotation.hooks.get_cached_server_config",
            new=AsyncMock(return_value=_make_server_config(blocked_role_ids=(999,))),
        ) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 20)),
        )
    mock_get_cfg.assert_awaited_once_with(server_id=111)
    mock_notify.assert_not_called()

    # Cold config fallback notifies when a blocked role changed.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch("handlers.rotation.hooks.peek_cached_server_config", return_value=None),
        patch(
            "handlers.rotation.hooks.get_cached_server_config",
            new=AsyncMock(return_value=_make_server_config(blocked_role_ids=(999,))),
        ) as mock_get_cfg,
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 999)),
        )
    mock_get_cfg.assert_awaited_once_with(server_id=111)
    mock_notify.assert_called_once_with(user_id=222, server_id=111)

    # Cold config fallback suppresses DB errors cleanly.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch("handlers.rotation.hooks.peek_cached_server_config", return_value=None),
        patch(
            "handlers.rotation.hooks.get_cached_server_config",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 999)),
        )
    mock_notify.assert_not_called()

    # Cancellation always propagates.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch("handlers.rotation.hooks.peek_cached_server_config", return_value=None),
        patch(
            "handlers.rotation.hooks.get_cached_server_config",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await handle_rotation_member_update(
            bot=bot,
            before=_make_member(role_ids=(10,)),
            after=_make_member(role_ids=(10, 999)),
        )


async def test_member_update_reads_member_roles_property_once() -> None:
    class _CountingMember:
        def __init__(self, *, role_ids: tuple[int, ...]) -> None:
            self.id = 222
            self.bot = False
            self.system = False
            self.guild = MagicMock(spec=discord.Guild)
            self.guild.id = 111
            self._roles = [_make_role(rid) for rid in role_ids]
            self.roles_reads = 0

        @property
        def roles(self) -> list[MagicMock]:
            self.roles_reads += 1
            return list(self._roles)

    before = _CountingMember(role_ids=(10,))
    after = _CountingMember(role_ids=(10, 999))
    running_bindings = {555: _make_binding(rotation_status=RotationStatus.RUNNING)}

    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=running_bindings),
        patch(
            "handlers.rotation.hooks.peek_cached_server_config",
            return_value=_make_server_config(blocked_role_ids=(999,)),
        ),
        patch("handlers.rotation.hooks.notify_rotation_user_updated") as mock_notify,
    ):
        await handle_rotation_member_update(bot=_make_bot(), before=before, after=after)

    assert before.roles_reads == 1
    assert after.roles_reads == 1
    mock_notify.assert_called_once_with(user_id=222, server_id=111)


async def test_member_remove_skips_fast_guards_and_zero_rotation_guilds() -> None:
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings") as mock_peek,
        patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
    ):
        await handle_rotation_member_remove(bot=_make_bot(connect_db=False), member=_make_member())
        await handle_rotation_member_remove(bot=_make_bot(), member=_make_member(bot=True))
        await handle_rotation_member_remove(bot=_make_bot(), member=_make_member(system=True))
        for bad_guild_id in (None, 0, -1, True):
            await handle_rotation_member_remove(bot=_make_bot(), member=_make_member(guild_id=bad_guild_id))
        for bad_user_id in (None, 0, -2, False):
            await handle_rotation_member_remove(bot=_make_bot(), member=_make_member(user_id=bad_user_id))

    mock_peek.assert_not_called()
    mock_reconcile.assert_not_awaited()

    for warm_bindings in ({}, {555: _make_binding(party_kind=PartyKind.STANDARD, rotation_status=None)}):
        with (
            patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=warm_bindings),
            patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
        ):
            await handle_rotation_member_remove(bot=_make_bot(), member=_make_member())
        mock_reconcile.assert_not_awaited()


async def test_member_remove_reconciles_stopped_running_and_cold_guilds_with_error_isolation() -> None:
    bot = _make_bot()
    member = _make_member(user_id=222, guild_id=111)

    for bindings in (
        {555: _make_binding(rotation_status=RotationStatus.STOPPED)},
        {555: _make_binding(rotation_status=RotationStatus.RUNNING)},
        None,
    ):
        with (
            patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=bindings),
            patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
        ):
            await handle_rotation_member_remove(bot=bot, member=member)

        mock_reconcile.assert_awaited_once()
        ctx = mock_reconcile.await_args.kwargs["ctx"]
        assert isinstance(ctx, GuildContext)
        assert ctx.guild_id == 111
        assert ctx.guild is member.guild
        assert ctx.bot is bot
        assert mock_reconcile.await_args.kwargs["user_ids"] == (222,)

    # Unexpected exceptions are caught cleanly.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=None),
        patch(
            "handlers.rotation.hooks.reconcile_departed_guild_members",
            new=AsyncMock(side_effect=RuntimeError("cleanup failure")),
        ),
    ):
        await handle_rotation_member_remove(bot=bot, member=member)

    # Cancellation always propagates.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=None),
        patch(
            "handlers.rotation.hooks.reconcile_departed_guild_members",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await handle_rotation_member_remove(bot=bot, member=member)


async def test_raw_member_remove_skips_fast_guards_and_zero_rotation_guilds() -> None:
    bot = _make_bot()
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings") as mock_peek,
        patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
    ):
        await handle_rotation_raw_member_remove(
            bot=_make_bot(connect_db=False),
            payload=_make_raw_member_remove_payload(),
        )
        await handle_rotation_raw_member_remove(
            bot=bot,
            payload=_make_raw_member_remove_payload(bot=True),
        )
        await handle_rotation_raw_member_remove(
            bot=bot,
            payload=_make_raw_member_remove_payload(system=True),
        )
        for bad_guild_id in (None, 0, -1, True):
            await handle_rotation_raw_member_remove(
                bot=bot,
                payload=_make_raw_member_remove_payload(guild_id=bad_guild_id),
            )
        for bad_user_id in (None, 0, -2, False):
            await handle_rotation_raw_member_remove(
                bot=bot,
                payload=_make_raw_member_remove_payload(user_id=bad_user_id),
            )

    mock_peek.assert_not_called()
    mock_reconcile.assert_not_awaited()
    bot.get_guild.assert_not_called()

    for warm_bindings in ({}, {555: _make_binding(party_kind=PartyKind.STANDARD, rotation_status=None)}):
        with (
            patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=warm_bindings),
            patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
        ):
            await handle_rotation_raw_member_remove(bot=bot, payload=_make_raw_member_remove_payload())
        mock_reconcile.assert_not_awaited()
        bot.get_guild.assert_not_called()


async def test_raw_member_remove_reconciles_stopped_running_and_cold_guilds_with_error_isolation() -> None:
    bot = _make_bot()
    resolved_guild = MagicMock(spec=discord.Guild)
    payload = _make_raw_member_remove_payload(user_id=222, guild_id=111)

    for bindings, expected_guild in (
        ({555: _make_binding(rotation_status=RotationStatus.STOPPED)}, resolved_guild),
        ({555: _make_binding(rotation_status=RotationStatus.RUNNING)}, resolved_guild),
        (None, None),
    ):
        bot.get_guild.return_value = expected_guild
        with (
            patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=bindings),
            patch("handlers.rotation.hooks.reconcile_departed_guild_members", new=AsyncMock()) as mock_reconcile,
        ):
            await handle_rotation_raw_member_remove(bot=bot, payload=payload)

        mock_reconcile.assert_awaited_once()
        ctx = mock_reconcile.await_args.kwargs["ctx"]
        assert isinstance(ctx, GuildContext)
        assert ctx.guild_id == 111
        assert ctx.guild is expected_guild
        assert ctx.bot is bot
        assert mock_reconcile.await_args.kwargs["user_ids"] == (222,)

    # Unexpected exceptions are caught cleanly.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=None),
        patch(
            "handlers.rotation.hooks.reconcile_departed_guild_members",
            new=AsyncMock(side_effect=RuntimeError("cleanup failure")),
        ),
    ):
        await handle_rotation_raw_member_remove(bot=bot, payload=payload)

    # Cancellation always propagates.
    with (
        patch("handlers.rotation.hooks.peek_cached_server_channel_bindings", return_value=None),
        patch(
            "handlers.rotation.hooks.reconcile_departed_guild_members",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await handle_rotation_raw_member_remove(bot=bot, payload=payload)
