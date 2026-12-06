from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import EmbedColor
from db.errors import TimeoutLookupError
from db.models import ServerConfig, UserTimeout
from services.config.actions import (
    clear_fame_emoji,
    process_emoji_picker_reaction,
    reset_server_config,
    update_admin_roles,
    update_embed_color,
    update_fame_emojis,
    update_party_divider_role,
)
from services.config.errors import ConfigError, ConfigErrorCode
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
        pytest.raises(ConfigError) as db_exc,
    ):
        await update_embed_color(db=db, guild_id=111, embed_color="gold")
    assert db_exc.value.code is ConfigErrorCode.SAVE_FAILED
    assert db_exc.value.context.action == "embed_color"
    assert db_exc.value.context.is_db_error is True

    with (
        patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=ValueError("bad"))),
        pytest.raises(ConfigError) as non_db_exc,
    ):
        await update_embed_color(db=db, guild_id=111, embed_color="bad")
    assert non_db_exc.value.code is ConfigErrorCode.SAVE_FAILED
    assert non_db_exc.value.context.action == "embed_color"
    assert non_db_exc.value.context.is_db_error is False


async def test_update_admin_roles_enforces_lockout_saves_and_wraps_errors():
    db = MagicMock()
    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    updated = ServerConfig(server_id="111", admin_role_ids=["999", "888"])

    with (
        patch("services.config.actions.set_admin_roles", new=AsyncMock()) as mock_set,
        pytest.raises(ConfigError) as lockout_exc,
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["888"])
    assert lockout_exc.value.code is ConfigErrorCode.SELF_LOCKOUT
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
            "services.config.actions.set_admin_roles", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))
        ),
        pytest.raises(ConfigError) as db_exc,
    ):
        await update_admin_roles(db=db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["999"])
    assert db_exc.value.code is ConfigErrorCode.SAVE_FAILED
    assert db_exc.value.context.action == "admin_roles"
    assert db_exc.value.context.is_db_error is True


async def test_update_party_divider_role_validates_saves_and_wraps_errors():
    db = MagicMock()
    guild = _make_guild()
    bot_top = MagicMock(spec=discord.Role, id=777, position=5)
    bot_top.is_default = MagicMock(return_value=False)
    bot_top.__ge__ = lambda self, other: self.position >= other.position
    guild.me = MagicMock(spec=discord.Member, top_role=bot_top)

    bad_role = MagicMock(spec=discord.Role, id=888, position=6)
    bad_role.is_default = MagicMock(return_value=False)
    bad_role.__ge__ = lambda self, other: self.position >= other.position

    with (
        patch("services.config.actions.set_party_divider_role", new=AsyncMock()) as mock_set,
        pytest.raises(ConfigError) as divider_exc,
    ):
        await update_party_divider_role(db=db, guild=guild, role=bad_role)
    assert divider_exc.value.code is ConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE
    mock_set.assert_not_awaited()

    valid_role = MagicMock(spec=discord.Role, id=500, position=3)
    valid_role.is_default = MagicMock(return_value=False)
    valid_role.__ge__ = lambda self, other: self.position >= other.position
    updated = ServerConfig(server_id="111", party_divider_role_id="500")
    with patch("services.config.actions.set_party_divider_role", new=AsyncMock(return_value=updated)) as mock_set:
        assert await update_party_divider_role(db=db, guild=guild, role=valid_role) == updated
    mock_set.assert_awaited_once_with(db=db, server_id="111", role_id="500")

    cleared = ServerConfig(server_id="111", party_divider_role_id=None)
    with patch("services.config.actions.set_party_divider_role", new=AsyncMock(return_value=cleared)) as mock_set:
        assert await update_party_divider_role(db=db, guild=guild, role=None) == cleared
    mock_set.assert_awaited_once_with(db=db, server_id="111", role_id=None)

    with (
        patch(
            "services.config.actions.set_party_divider_role",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("down")),
        ),
        pytest.raises(ConfigError) as db_exc,
    ):
        await update_party_divider_role(db=db, guild=guild, role=valid_role)
    assert db_exc.value.code is ConfigErrorCode.SAVE_FAILED
    assert db_exc.value.context.action == "party_divider_role"
    assert db_exc.value.context.is_db_error is True


async def test_update_and_clear_fame_emojis_and_reset_server_config():
    db = MagicMock()
    emoji_cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")
    cleared_cfg = ServerConfig(server_id="111", fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.config.actions.set_fame_emojis", new=AsyncMock()) as mock_set,
        pytest.raises(ConfigError) as same_exc,
    ):
        await update_fame_emojis(db=db, guild_id=111, fame_emoji_id="⭐", defame_emoji_id="⭐️")
    assert same_exc.value.code is ConfigErrorCode.SAME_FAME_EMOJI
    mock_set.assert_not_awaited()

    with patch("services.config.actions.set_fame_emojis", new=AsyncMock(return_value=cleared_cfg)) as mock_set:
        res = await clear_fame_emoji(db=db, guild_id=111, config=emoji_cfg, field="fame")
    assert res == cleared_cfg
    mock_set.assert_awaited_once_with(db=db, server_id="111", fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.config.actions.set_fame_emojis", new=AsyncMock(side_effect=RuntimeError("write fail"))),
        pytest.raises(ConfigError) as emoji_err,
    ):
        await update_fame_emojis(db=db, guild_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    assert emoji_err.value.code is ConfigErrorCode.SAVE_FAILED
    assert emoji_err.value.context.action == "fame_emojis"
    assert emoji_err.value.context.is_db_error is False

    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    mod_admin = _make_member(roles=[999], moderate_members=True)
    default_cfg = ServerConfig(server_id="111")

    with (
        patch("services.config.actions.upsert_server_config", new=AsyncMock()) as mock_upsert,
        pytest.raises(ConfigError) as lockout_exc,
    ):
        await reset_server_config(db=db, guild_id=111, actor=non_mod_admin)
    assert lockout_exc.value.code is ConfigErrorCode.SELF_LOCKOUT
    mock_upsert.assert_not_awaited()

    with patch("services.config.actions.upsert_server_config", new=AsyncMock(return_value=default_cfg)) as mock_upsert:
        assert await reset_server_config(db=db, guild_id=111, actor=mod_admin) == default_cfg
    mock_upsert.assert_awaited_once_with(db=db, server_id="111")

    with (
        patch("services.config.actions.upsert_server_config", new=AsyncMock(side_effect=TimeoutError("timeout"))),
        pytest.raises(ConfigError) as reset_err,
    ):
        await reset_server_config(db=db, guild_id=111, actor=mod_admin)
    assert reset_err.value.code is ConfigErrorCode.SAVE_FAILED
    assert reset_err.value.context.action == "reset"
    assert reset_err.value.context.is_db_error is True


async def test_process_emoji_picker_reaction_timeout_auth_and_load_errors():
    db = MagicMock()
    guild = _make_guild()
    admin = _make_member(roles=[999])
    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires)

    with patch("services.config.actions.fetch_active_timeout", new=AsyncMock(side_effect=TimeoutLookupError("err"))):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "load_error"
    assert out.is_db_error is True

    with patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=timeout)):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "timeout"
    assert out.expires_at == expires

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock()) as mock_auth,
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=None, field="fame", raw_emoji="⭐"
        )
    assert out.status == "unauthorized"
    mock_auth.assert_not_awaited()

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())),
    ):
        out = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert out.status == "unauthorized"

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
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
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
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
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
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
    assert isinstance(unreadable.error, ConfigError) and unreadable.error.code is ConfigErrorCode.EMOJI_UNREADABLE
    assert external.status == "retry"
    assert isinstance(external.error, ConfigError) and external.error.code is ConfigErrorCode.EMOJI_EXTERNAL
    assert collision.status == "retry"
    assert isinstance(collision.error, ConfigError) and collision.error.code is ConfigErrorCode.SAME_FAME_EMOJI

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.config.actions.authorize_server_admin", new=AsyncMock(return_value=initial)),
        patch(
            "services.config.actions.update_fame_emojis",
            new=AsyncMock(side_effect=ConfigError.save_failed(action="fame_emojis", is_db_error=True)),
        ),
    ):
        save_err = await process_emoji_picker_reaction(
            db=db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="555001"
        )
    assert save_err.status == "save_error"
    assert save_err.is_db_error is True

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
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
