from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import EmbedColor
from db.errors import AccessCheckLookupError, RoleOverlapError
from db.models import ServerConfig
from services.common import UserAccessRestriction
from services.config.actions import (
    clear_fame_emoji,
    load_server_config,
    process_emoji_picker_reaction,
    reset_server_config,
    update_admin_roles,
    update_blocked_roles,
    update_embed_color,
    update_fame_emojis,
)
from services.config.errors import (
    AdminBlockedRoleOverlapError,
    BlockedRoleSelfLockoutError,
    ConfigSaveError,
    InvalidEmojiInputError,
    SameFameEmojiError,
    SelfLockoutError,
)
from services.errors import AdminPermissionError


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


async def test_load_server_config_delegates_to_db():
    db = MagicMock()
    expected = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)

    with patch("services.config.actions.get_server_config", new=AsyncMock(return_value=expected)) as mock_get:
        assert await load_server_config(db=db, guild_id=111) == expected
    mock_get.assert_awaited_once_with(db=db, server_id="111")


async def test_update_embed_color_success_and_error_classification():
    db = MagicMock()
    expected = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)

    with patch("services.config.actions.set_embed_color", new=AsyncMock(return_value=expected)) as mock_set:
        assert await update_embed_color(db=db, guild_id=111, embed_color="gold") == expected
    mock_set.assert_awaited_once_with(db=db, server_id="111", embed_color="gold")

    with (
        patch(
            "services.config.actions.set_embed_color", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))
        ),
        pytest.raises(ConfigSaveError) as db_exc,
    ):
        await update_embed_color(db=db, guild_id=111, embed_color="gold")
    assert db_exc.value.action == "embed_color"
    assert db_exc.value.is_db_error is True

    with (
        patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=ValueError("bad"))),
        pytest.raises(ConfigSaveError) as non_db_exc,
    ):
        await update_embed_color(db=db, guild_id=111, embed_color="bad")
    assert non_db_exc.value.action == "embed_color"
    assert non_db_exc.value.is_db_error is False


async def test_update_admin_roles_enforces_lockout_saves_and_wraps_errors():
    db = MagicMock()
    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    updated = ServerConfig(server_id="111", admin_role_ids=["999", "888"])

    with (
        patch("services.config.actions.set_admin_roles", new=AsyncMock()) as mock_set,
        pytest.raises(SelfLockoutError),
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["888"])
    mock_set.assert_not_awaited()

    with (
        patch("services.config.actions.set_admin_roles", new=AsyncMock()) as mock_set,
        pytest.raises(SelfLockoutError),
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=[" 888 "])
    mock_set.assert_not_awaited()

    with (
        patch("services.config.actions.set_admin_roles", new=AsyncMock()) as mock_set,
        pytest.raises(ConfigSaveError) as invalid_exc,
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=[""])
    assert invalid_exc.value.action == "admin_roles"
    assert invalid_exc.value.is_db_error is False
    mock_set.assert_not_awaited()

    with patch("services.config.actions.set_admin_roles", new=AsyncMock(return_value=updated)) as mock_set:
        res = await update_admin_roles(
            db=db,
            guild_id=111,
            actor=non_mod_admin,
            proposed_role_ids=(rid for rid in ("999", "888")),
        )
    assert res == updated
    mock_set.assert_awaited_once_with(db=db, server_id="111", role_ids=["999", "888"])

    with (
        patch(
            "services.config.actions.set_admin_roles",
            new=AsyncMock(side_effect=RoleOverlapError(overlapping_role_ids=["888"])),
        ),
        pytest.raises(AdminBlockedRoleOverlapError) as overlap_exc,
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["999", "888"])
    assert overlap_exc.value.overlapping_role_ids == ("888",)

    with (
        patch(
            "services.config.actions.set_admin_roles", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))
        ),
        pytest.raises(ConfigSaveError) as db_exc,
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["999"])
    assert db_exc.value.action == "admin_roles"
    assert db_exc.value.is_db_error is True


async def test_update_blocked_roles_enforces_self_block_saves_and_wraps_errors():
    db = MagicMock()
    actor = _make_member(roles=[999], moderate_members=True)
    updated = ServerConfig(server_id="111", blocked_role_ids=["777", "888"])

    with (
        patch("services.config.actions.set_blocked_roles", new=AsyncMock()) as mock_set,
        pytest.raises(BlockedRoleSelfLockoutError),
    ):
        await update_blocked_roles(db=db, guild_id=111, actor=actor, proposed_role_ids=["999"])
    mock_set.assert_not_awaited()

    with (
        patch("services.config.actions.set_blocked_roles", new=AsyncMock()) as mock_set,
        pytest.raises(BlockedRoleSelfLockoutError),
    ):
        await update_blocked_roles(db=db, guild_id=111, actor=actor, proposed_role_ids=[" 999 "])
    mock_set.assert_not_awaited()

    with (
        patch("services.config.actions.set_blocked_roles", new=AsyncMock()) as mock_set,
        pytest.raises(ConfigSaveError) as invalid_exc,
    ):
        await update_blocked_roles(db=db, guild_id=111, actor=actor, proposed_role_ids=[""])
    assert invalid_exc.value.action == "blocked_roles"
    assert invalid_exc.value.is_db_error is False
    mock_set.assert_not_awaited()

    with patch("services.config.actions.set_blocked_roles", new=AsyncMock(return_value=updated)) as mock_set:
        res = await update_blocked_roles(
            db=db,
            guild_id=111,
            actor=actor,
            proposed_role_ids=(rid for rid in ("777", "888")),
        )
    assert res == updated
    mock_set.assert_awaited_once_with(db=db, server_id="111", role_ids=["777", "888"])

    with (
        patch(
            "services.config.actions.set_blocked_roles",
            new=AsyncMock(side_effect=RoleOverlapError(overlapping_role_ids=["777", "888"])),
        ),
        pytest.raises(AdminBlockedRoleOverlapError) as overlap_exc,
    ):
        await update_blocked_roles(db=db, guild_id=111, actor=actor, proposed_role_ids=["777", "888"])
    assert overlap_exc.value.overlapping_role_ids == ("777", "888")

    with (
        patch(
            "services.config.actions.set_blocked_roles",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("down")),
        ),
        pytest.raises(ConfigSaveError) as db_exc,
    ):
        await update_blocked_roles(db=db, guild_id=111, actor=actor, proposed_role_ids=["777"])
    assert db_exc.value.action == "blocked_roles"
    assert db_exc.value.is_db_error is True


async def test_update_and_clear_fame_emojis_and_reset_server_config():
    db = MagicMock()
    emoji_cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")
    cleared_cfg = ServerConfig(server_id="111", fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.config.actions.set_fame_emojis", new=AsyncMock()) as mock_set,
        pytest.raises(SameFameEmojiError),
    ):
        await update_fame_emojis(db=db, guild_id=111, fame_emoji_id="⭐", defame_emoji_id="⭐️")
    mock_set.assert_not_awaited()

    with patch("services.config.actions.set_fame_emojis", new=AsyncMock(return_value=cleared_cfg)) as mock_set:
        res = await clear_fame_emoji(db=db, guild_id=111, config=emoji_cfg, field="fame")
    assert res == cleared_cfg
    mock_set.assert_awaited_once_with(db=db, server_id="111", fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.config.actions.set_fame_emojis", new=AsyncMock(side_effect=RuntimeError("write fail"))),
        pytest.raises(ConfigSaveError) as emoji_err,
    ):
        await update_fame_emojis(db=db, guild_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    assert emoji_err.value.action == "fame_emojis"
    assert emoji_err.value.is_db_error is False

    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    mod_admin = _make_member(roles=[999], moderate_members=True)
    default_cfg = ServerConfig(server_id="111")

    with (
        patch("services.config.actions.upsert_server_config", new=AsyncMock()) as mock_upsert,
        pytest.raises(SelfLockoutError),
    ):
        await reset_server_config(db=db, guild_id=111, actor=non_mod_admin)
    mock_upsert.assert_not_awaited()

    with patch("services.config.actions.upsert_server_config", new=AsyncMock(return_value=default_cfg)) as mock_upsert:
        assert await reset_server_config(db=db, guild_id=111, actor=mod_admin) == default_cfg
    mock_upsert.assert_awaited_once_with(db=db, server_id="111")

    with (
        patch("services.config.actions.upsert_server_config", new=AsyncMock(side_effect=TimeoutError("timeout"))),
        pytest.raises(ConfigSaveError) as reset_err,
    ):
        await reset_server_config(db=db, guild_id=111, actor=mod_admin)
    assert reset_err.value.action == "reset"
    assert reset_err.value.is_db_error is True


async def test_process_emoji_picker_reaction_restriction_auth_and_load_errors():
    db = MagicMock()
    guild = _make_guild()
    admin = _make_member(roles=[999])
    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    timeout_restriction = UserAccessRestriction(reason="timeout", expires_at=expires)
    blocked_restriction = UserAccessRestriction(reason="blocked_role")

    with patch(
        "services.config.actions.get_user_access_restriction",
        new=AsyncMock(side_effect=AccessCheckLookupError("err")),
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "load_error"
    assert out.is_db_error is True

    with patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=timeout_restriction)):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "restricted"
    assert out.restriction == timeout_restriction

    with patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=blocked_restriction)):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "restricted"
    assert out.restriction == blocked_restriction

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_access,
        patch("services.config.actions.authorize_server_admin", new=AsyncMock()) as mock_auth,
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=None, field="fame", raw_emoji="⭐"
        )
    assert out.status == "unauthorized"
    mock_access.assert_not_awaited()
    mock_auth.assert_not_awaited()

    # Unmocked access check with non-empty blocked_role_ids does not re-fetch when actor is None.
    blocked_cfg = ServerConfig(server_id="111", blocked_role_ids=["777"])
    guild.fetch_member = AsyncMock()
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)) as mock_cfg,
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=None, field="fame", raw_emoji="⭐"
        )
    assert out.status == "unauthorized"
    mock_cfg.assert_not_awaited()
    guild.fetch_member.assert_not_awaited()

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())),
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "unauthorized"

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch(
            "services.config.actions.authorize_server_admin",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("down")),
        ),
    ):
        db_load_err = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert db_load_err.status == "load_error"
    assert db_load_err.is_db_error is True

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(side_effect=RuntimeError("corrupt"))),
    ):
        other_load_err = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert other_load_err.status == "load_error"
    assert other_load_err.is_db_error is False


async def test_process_emoji_picker_reaction_retry_save_error_and_saved():
    db = MagicMock()
    guild = _make_guild(emoji_ids=[555001])
    admin = _make_member(roles=[999])
    initial = ServerConfig(server_id="111", admin_role_ids=["999"], defame_emoji_id="👎")
    saved = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="555001", defame_emoji_id="👎")

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch("services.config.actions.update_fame_emojis", new=AsyncMock()) as mock_update,
    ):
        unreadable = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji=None
        )
        external = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="999999"
        )
        collision = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="👎"
        )
    mock_update.assert_not_awaited()
    assert unreadable.status == "retry"
    assert unreadable.config == initial
    assert isinstance(unreadable.error, InvalidEmojiInputError) and unreadable.error.reason == "unreadable"
    assert external.status == "retry"
    assert isinstance(external.error, InvalidEmojiInputError) and external.error.reason == "external_emoji"
    assert collision.status == "retry"
    assert isinstance(collision.error, SameFameEmojiError)

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch(
            "services.config.actions.update_fame_emojis",
            new=AsyncMock(side_effect=ConfigSaveError(action="fame_emojis", is_db_error=True)),
        ),
    ):
        save_err = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="555001"
        )
    assert save_err.status == "save_error"
    assert save_err.is_db_error is True

    with (
        patch("services.config.actions.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch("services.config.actions.update_fame_emojis", new=AsyncMock(return_value=saved)) as mock_update,
    ):
        saved_out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="<:star:555001>"
        )
    assert saved_out.status == "saved"
    assert saved_out.config == saved
    mock_update.assert_awaited_once_with(
        db=db,
        guild_id=111,
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )
