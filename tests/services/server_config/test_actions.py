from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from sqlalchemy.exc import OperationalError

from data.common.errors import RoleOverlapError
from domain.errors import AdminPermissionError
from domain.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor
from domain.server_config.errors import ServerConfigError, ServerConfigErrorCode
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
)
from services.context import GuildContext
from services.errors import RestrictionVerificationError, ServerConfigLookupError, TimeoutLookupError
from services.server_config.actions import (
    clear_fame_emoji,
    process_emoji_picker_reaction,
    reset_server_config,
    update_admin_roles,
    update_blocked_roles,
    update_embed_color,
    update_fame_emojis,
    update_party_divider_role,
)
from tests.factories import make_server_config

NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def _make_role(role_id: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    return role


def _make_member(
    *,
    roles: list[int] | None = None,
    moderate_members: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.roles = [_make_role(rid) for rid in (roles or [])]
    member.guild_permissions = discord.Permissions(moderate_members=moderate_members)
    return member


def _make_guild(*, emoji_ids: list[int] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    emoji_map = {eid: MagicMock(spec=discord.Emoji, id=eid) for eid in (emoji_ids or [555001])}
    guild.get_emoji = MagicMock(side_effect=lambda eid: emoji_map.get(eid))
    return guild


async def test_update_embed_color_success_and_error_propagation():
    ctx = GuildContext(guild_id=111, curr_time=NOW)
    expected = make_server_config(server_id=111, embed_color=EmbedColor.GOLD)

    with patch(
        "services.server_config.actions.update_server_config", new=AsyncMock(return_value=expected)
    ) as mock_update:
        assert await update_embed_color(ctx=ctx, embed_color="gold") == expected
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, embed_color="gold")

    with (
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
        pytest.raises(OperationalError),
    ):
        await update_embed_color(ctx=ctx, embed_color="gold")

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock(side_effect=ValueError("bad"))),
        pytest.raises(ValueError),
    ):
        await update_embed_color(ctx=ctx, embed_color="bad")


async def test_update_admin_roles_enforces_lockout_disjointness_saves_and_propagates_errors():
    ctx = GuildContext(guild_id=111, curr_time=NOW)
    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    updated = make_server_config(server_id=111, admin_role_ids=[999, 888])
    clear_cfg = make_server_config(server_id=111, blocked_role_ids=[777])

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as lockout_exc,
    ):
        await update_admin_roles(ctx=ctx, actor=non_mod_admin, proposed_role_ids=[888])
    assert lockout_exc.value.code is ServerConfigErrorCode.SELF_LOCKOUT
    mock_update.assert_not_awaited()

    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=clear_cfg)) as mock_get,
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as overlap_exc,
    ):
        await update_admin_roles(ctx=ctx, actor=non_mod_admin, proposed_role_ids=["999", "777"])
    mock_get.assert_awaited_once_with(server_id=111)
    assert overlap_exc.value.code is ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP
    assert overlap_exc.value.context.role_ids == ("777",)
    assert overlap_exc.value.context.overlap_target == "admin"
    mock_update.assert_not_awaited()

    # Concurrent overlap on DB upsert translates RoleOverlapError to ServerConfigError
    with (
        patch(
            "services.server_config.actions.get_server_config",
            new=AsyncMock(side_effect=[make_server_config(server_id=111), clear_cfg]),
        ),
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap")),
        ),
        pytest.raises(ServerConfigError) as concurrent_exc,
    ):
        await update_admin_roles(ctx=ctx, actor=non_mod_admin, proposed_role_ids=[999, 777])
    assert concurrent_exc.value.code is ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP
    assert concurrent_exc.value.context.role_ids == ("777",)
    assert concurrent_exc.value.context.overlap_target == "admin"

    # Non-overlap ValueError propagates directly without reloading latest config
    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=clear_cfg)) as mock_get,
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=ValueError("invalid something")),
        ),
        pytest.raises(ValueError, match="invalid something"),
    ):
        await update_admin_roles(ctx=ctx, actor=non_mod_admin, proposed_role_ids=[999])
    mock_get.assert_awaited_once_with(server_id=111)

    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=clear_cfg)),
        patch(
            "services.server_config.actions.update_server_config", new=AsyncMock(return_value=updated)
        ) as mock_update,
    ):
        res = await update_admin_roles(
            ctx=ctx,
            actor=non_mod_admin,
            proposed_role_ids=(rid for rid in ("999", "888")),
        )
    assert res == updated
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, admin_role_ids=[999, 888])

    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=clear_cfg)),
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
        pytest.raises(OperationalError),
    ):
        await update_admin_roles(ctx=ctx, actor=non_mod_admin, proposed_role_ids=[999])


async def test_update_blocked_roles_validates_everyone_self_overlap_party_roles_and_saves():
    ctx = GuildContext(guild_id=111, curr_time=NOW)
    actor = _make_member(roles=[999], moderate_members=True)
    existing_cfg = make_server_config(server_id=111, admin_role_ids=[999, 555])

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as everyone_exc,
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[111])
    assert everyone_exc.value.code is ServerConfigErrorCode.BLOCKED_EVERYONE_ROLE
    assert everyone_exc.value.context.role_id == "111"
    mock_update.assert_not_awaited()

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as self_exc,
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[777, 999])
    assert self_exc.value.code is ServerConfigErrorCode.BLOCKED_SELF_ROLE
    assert self_exc.value.context.role_ids == ("999",)
    mock_update.assert_not_awaited()

    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=existing_cfg)) as mock_get,
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as overlap_exc,
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[777, 555])
    mock_get.assert_awaited_once_with(server_id=111)
    assert overlap_exc.value.code is ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP
    assert overlap_exc.value.context.role_ids == ("555",)
    assert overlap_exc.value.context.overlap_target == "blocked"
    mock_update.assert_not_awaited()

    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=existing_cfg)),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[666])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as party_exc,
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[777, 666])
    assert party_exc.value.code is ServerConfigErrorCode.BLOCKED_PARTY_ROLE
    assert party_exc.value.context.role_ids == ("666",)
    mock_update.assert_not_awaited()

    # Concurrent overlap on DB upsert translates RoleOverlapError to ServerConfigError
    with (
        patch(
            "services.server_config.actions.get_server_config",
            new=AsyncMock(side_effect=[make_server_config(server_id=111), existing_cfg]),
        ),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=RoleOverlapError("admin_role_ids and blocked_role_ids cannot overlap")),
        ),
        pytest.raises(ServerConfigError) as concurrent_exc,
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[555])
    assert concurrent_exc.value.code is ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP
    assert concurrent_exc.value.context.role_ids == ("555",)
    assert concurrent_exc.value.context.overlap_target == "blocked"

    # Non-overlap ValueError propagates directly without reloading latest config
    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=existing_cfg)) as mock_get,
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(side_effect=ValueError("bad role"))),
        pytest.raises(ValueError, match="bad role"),
    ):
        await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[777])
    mock_get.assert_awaited_once_with(server_id=111)

    saved = make_server_config(server_id=111, admin_role_ids=[999, 555], blocked_role_ids=[777, 888])
    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=existing_cfg)),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved)) as mock_update,
    ):
        res = await update_blocked_roles(
            ctx=ctx,
            actor=actor,
            proposed_role_ids=["777", "888", "777"],
        )
    assert res == saved
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, blocked_role_ids=[777, 888])

    # Clearing blocked roles skips config/party lookup
    cleared = make_server_config(server_id=111, admin_role_ids=[999, 555], blocked_role_ids=[])
    with (
        patch("services.server_config.actions.get_server_config", new=AsyncMock()) as mock_get,
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock()) as mock_party,
        patch(
            "services.server_config.actions.update_server_config", new=AsyncMock(return_value=cleared)
        ) as mock_update,
    ):
        res_clear = await update_blocked_roles(ctx=ctx, actor=actor, proposed_role_ids=[])
    assert res_clear == cleared
    mock_get.assert_not_awaited()
    mock_party.assert_not_awaited()
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, blocked_role_ids=[])


async def test_update_party_divider_role_validates_saves_and_propagates_errors():
    guild = _make_guild()
    ctx = GuildContext.from_guild(guild=guild, curr_time=NOW)
    bot_top = MagicMock(spec=discord.Role, id=777, position=5)
    bot_top.is_default = MagicMock(return_value=False)
    bot_top.__ge__ = lambda self, other: self.position >= other.position
    guild.me = MagicMock(spec=discord.Member, top_role=bot_top)

    bad_role = MagicMock(spec=discord.Role, id=888, position=6)
    bad_role.is_default = MagicMock(return_value=False)
    bad_role.__ge__ = lambda self, other: self.position >= other.position

    with pytest.raises(ValueError, match=r"GuildContext\.guild is required"):
        await update_party_divider_role(ctx=GuildContext(guild_id=111), role=bad_role)

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as divider_exc,
    ):
        await update_party_divider_role(ctx=ctx, role=bad_role)
    assert divider_exc.value.code is ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE
    mock_update.assert_not_awaited()

    valid_role = MagicMock(spec=discord.Role, id=500, position=3)
    valid_role.is_default = MagicMock(return_value=False)
    valid_role.__ge__ = lambda self, other: self.position >= other.position
    updated = make_server_config(server_id=111, party_divider_role_id=500)
    with patch(
        "services.server_config.actions.update_server_config", new=AsyncMock(return_value=updated)
    ) as mock_update:
        assert await update_party_divider_role(ctx=ctx, role=valid_role) == updated
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, party_divider_role_id=500)

    cleared = make_server_config(server_id=111, party_divider_role_id=None)
    with patch(
        "services.server_config.actions.update_server_config", new=AsyncMock(return_value=cleared)
    ) as mock_update:
        assert await update_party_divider_role(ctx=ctx, role=None) == cleared
    mock_update.assert_awaited_once_with(server_id=111, curr_time=NOW, party_divider_role_id=None)

    with (
        patch(
            "services.server_config.actions.update_server_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
        pytest.raises(OperationalError),
    ):
        await update_party_divider_role(ctx=ctx, role=valid_role)


async def test_update_and_clear_fame_emojis_and_reset_server_config():
    ctx = GuildContext(guild_id=111, curr_time=NOW)
    emoji_cfg = make_server_config(server_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    cleared_cfg = make_server_config(server_id=111, fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as same_exc,
    ):
        await update_fame_emojis(ctx=ctx, fame_emoji_id="⭐", defame_emoji_id="⭐️")
    assert same_exc.value.code is ServerConfigErrorCode.SAME_FAME_EMOJI
    mock_update.assert_not_awaited()

    with patch(
        "services.server_config.actions.update_server_config", new=AsyncMock(return_value=cleared_cfg)
    ) as mock_update:
        res = await clear_fame_emoji(ctx=ctx, config=emoji_cfg, field="fame")
    assert res == cleared_cfg
    mock_update.assert_awaited_once_with(
        server_id=111,
        curr_time=NOW,
        fame_emoji_id=None,
        defame_emoji_id="👎",
    )

    with (
        patch(
            "services.server_config.actions.update_server_config", new=AsyncMock(side_effect=RuntimeError("write fail"))
        ),
        pytest.raises(RuntimeError),
    ):
        await update_fame_emojis(ctx=ctx, fame_emoji_id="⭐", defame_emoji_id="👎")

    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    mod_admin = _make_member(roles=[999], moderate_members=True)
    default_cfg = make_server_config(server_id=111)

    with (
        patch("services.server_config.actions.update_server_config", new=AsyncMock()) as mock_update,
        pytest.raises(ServerConfigError) as lockout_exc,
    ):
        await reset_server_config(ctx=ctx, actor=non_mod_admin)
    assert lockout_exc.value.code is ServerConfigErrorCode.SELF_LOCKOUT
    mock_update.assert_not_awaited()

    with patch(
        "services.server_config.actions.update_server_config", new=AsyncMock(return_value=default_cfg)
    ) as mock_update:
        assert await reset_server_config(ctx=ctx, actor=mod_admin) == default_cfg
    mock_update.assert_awaited_once_with(
        server_id=111,
        curr_time=NOW,
        embed_color=DEFAULT_EMBED_COLOR,
        admin_role_ids=(),
        blocked_role_ids=(),
        party_divider_role_id=None,
        fame_emoji_id=None,
        defame_emoji_id=None,
    )

    with (
        patch(
            "services.server_config.actions.update_server_config", new=AsyncMock(side_effect=TimeoutError("timeout"))
        ),
        pytest.raises(TimeoutError),
    ):
        await reset_server_config(ctx=ctx, actor=mod_admin)


async def test_process_emoji_picker_reaction_restriction_auth_and_load_errors():
    guild = _make_guild()
    ctx = GuildContext.from_guild(guild=guild, curr_time=NOW)
    admin = _make_member(roles=[999])
    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = TimeoutRestriction(expires_at=expires)
    blocked_restriction = BlockedRoleRestriction()

    with pytest.raises(ValueError, match=r"GuildContext\.guild is required"):
        await process_emoji_picker_reaction(
            ctx=GuildContext(guild_id=111),
            user_id=222,
            actor=admin,
            field="fame",
            raw_emoji="⭐",
        )

    for lookup_err in (
        TimeoutLookupError("err"),
        ServerConfigLookupError("cfg err"),
        RestrictionVerificationError("member fetch failed"),
    ):
        with patch("services.server_config.actions.check_user_restriction", new=AsyncMock(side_effect=lookup_err)):
            out = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐")
        assert out.status == "load_error"
        assert out.is_db_error is True

    with patch(
        "services.server_config.actions.check_user_restriction",
        new=AsyncMock(return_value=timeout_restriction),
    ) as mock_check:
        out = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐")
    assert out.status == "restricted"
    assert out.restriction == timeout_restriction
    assert mock_check.await_args is not None
    assert mock_check.await_args.kwargs["timeout"] == COLD_START_RESTRICTION_LOOKUP_SECONDS

    with patch(
        "services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=blocked_restriction)
    ):
        out = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐")
    assert out.status == "restricted"
    assert out.restriction == blocked_restriction

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.server_config.actions.authorize_server_admin", new=AsyncMock()) as mock_auth,
    ):
        out = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=None, field="fame", raw_emoji="⭐")
    assert out.status == "unauthorized"
    mock_auth.assert_not_awaited()

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "services.server_config.actions.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())
        ),
    ):
        out = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐")
    assert out.status == "unauthorized"

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "services.server_config.actions.authorize_server_admin",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        db_load_err = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert db_load_err.status == "load_error"
    assert db_load_err.is_db_error is True

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch(
            "services.server_config.actions.authorize_server_admin", new=AsyncMock(side_effect=RuntimeError("corrupt"))
        ),
    ):
        other_load_err = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert other_load_err.status == "load_error"
    assert other_load_err.is_db_error is False


async def test_process_emoji_picker_reaction_retry_save_error_and_saved():
    guild = _make_guild(emoji_ids=[555001])
    ctx = GuildContext.from_guild(guild=guild, curr_time=NOW)
    admin = _make_member(roles=[999])
    initial = make_server_config(server_id=111, admin_role_ids=[999], defame_emoji_id="👎")
    saved = make_server_config(server_id=111, admin_role_ids=[999], fame_emoji_id="555001", defame_emoji_id="👎")

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.server_config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch("services.server_config.actions.update_fame_emojis", new=AsyncMock()) as mock_update,
    ):
        unreadable = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji=None
        )
        external = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="999999"
        )
        collision = await process_emoji_picker_reaction(ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="👎")
    mock_update.assert_not_awaited()
    assert unreadable.status == "retry"
    assert unreadable.config == initial
    assert (
        isinstance(unreadable.error, ServerConfigError)
        and unreadable.error.code is ServerConfigErrorCode.EMOJI_UNREADABLE
    )
    assert external.status == "retry"
    assert isinstance(external.error, ServerConfigError) and external.error.code is ServerConfigErrorCode.EMOJI_EXTERNAL
    assert collision.status == "retry"
    assert (
        isinstance(collision.error, ServerConfigError) and collision.error.code is ServerConfigErrorCode.SAME_FAME_EMOJI
    )

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.server_config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch(
            "services.server_config.actions.update_fame_emojis",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        db_save_err = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="555001"
        )
    assert db_save_err.status == "save_error"
    assert db_save_err.is_db_error is True

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.server_config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch(
            "services.server_config.actions.update_fame_emojis",
            new=AsyncMock(side_effect=RuntimeError("write fail")),
        ),
    ):
        other_save_err = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="555001"
        )
    assert other_save_err.status == "save_error"
    assert other_save_err.is_db_error is False

    with (
        patch("services.server_config.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.server_config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch("services.server_config.actions.update_fame_emojis", new=AsyncMock(return_value=saved)) as mock_update,
    ):
        saved_out = await process_emoji_picker_reaction(
            ctx=ctx, user_id=222, actor=admin, field="fame", raw_emoji="<:star:555001>"
        )
    assert saved_out.status == "saved"
    assert saved_out.config == saved
    mock_update.assert_awaited_once_with(
        ctx=ctx,
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )


async def test_blocked_roles_and_reset_notify_rotation_hooks_only_when_blocked_roles_change_or_cold() -> None:
    from services.rotation_hooks import register_rotation_hook_listeners

    events: list[int] = []
    register_rotation_hook_listeners(on_server_config_updated=lambda sid: events.append(sid))

    ctx = GuildContext(guild_id=111, curr_time=NOW)
    mod_actor = _make_member(moderate_members=True)
    saved_777 = make_server_config(server_id=111, blocked_role_ids=[777])
    saved_reordered = make_server_config(server_id=111, blocked_role_ids=[888, 777])
    saved_empty = make_server_config(server_id=111, blocked_role_ids=[])

    # Cold cache: update_blocked_roles notifies, and reset_server_config notifies.
    with (
        patch("services.server_config.actions.peek_cached_server_config", return_value=None),
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=saved_empty)),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_777)),
    ):
        await update_blocked_roles(ctx=ctx, actor=mod_actor, proposed_role_ids=[777])
    assert events == [111]

    with (
        patch("services.server_config.actions.peek_cached_server_config", return_value=None),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_empty)),
    ):
        await reset_server_config(ctx=ctx, actor=mod_actor)
    assert events == [111, 111]

    # Warm cache: same blocked role set (even reordered) skips; changed set notifies.
    with (
        patch(
            "services.server_config.actions.peek_cached_server_config",
            return_value=make_server_config(server_id=111, blocked_role_ids=[777, 888]),
        ),
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=saved_empty)),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_reordered)),
    ):
        await update_blocked_roles(ctx=ctx, actor=mod_actor, proposed_role_ids=[888, 777])
    assert events == [111, 111]

    with (
        patch(
            "services.server_config.actions.peek_cached_server_config",
            return_value=make_server_config(server_id=111, blocked_role_ids=[777]),
        ),
        patch("services.server_config.actions.get_server_config", new=AsyncMock(return_value=saved_empty)),
        patch("services.server_config.actions.get_party_role_ids", new=AsyncMock(return_value=[])),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_reordered)),
    ):
        await update_blocked_roles(ctx=ctx, actor=mod_actor, proposed_role_ids=[888, 777])
    assert events == [111, 111, 111]

    # Validation error skips notification.
    with (
        patch(
            "services.server_config.actions.get_server_config",
            new=AsyncMock(return_value=make_server_config(server_id=111, admin_role_ids=[777])),
        ),
        patch("services.server_config.actions.update_server_config", new=AsyncMock()),
        pytest.raises(ServerConfigError),
    ):
        await update_blocked_roles(ctx=ctx, actor=mod_actor, proposed_role_ids=[777])
    assert events == [111, 111, 111]

    # Warm cache reset: empty blocked_role_ids skips; non-empty notifies.
    with (
        patch("services.server_config.actions.peek_cached_server_config", return_value=saved_empty),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_empty)),
    ):
        await reset_server_config(ctx=ctx, actor=mod_actor)
    assert events == [111, 111, 111]

    with (
        patch("services.server_config.actions.peek_cached_server_config", return_value=saved_777),
        patch("services.server_config.actions.update_server_config", new=AsyncMock(return_value=saved_empty)),
    ):
        await reset_server_config(ctx=ctx, actor=mod_actor)
    assert events == [111, 111, 111, 111]
