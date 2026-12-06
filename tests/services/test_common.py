import logging
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.models import ServerConfig
from services.common import authorize_server_admin, get_embed_color, is_role_at_or_above
from services.errors import AdminPermissionError


def _make_role(role_id: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    return role


def _make_member(
    *,
    roles: list[int] | None = None,
    permissions: discord.Permissions | None = None,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.roles = [_make_role(rid) for rid in (roles or [])]
    member.guild_permissions = permissions if permissions is not None else discord.Permissions.none()
    return member


async def test_get_embed_color_handles_none_configured_and_errors(caplog: pytest.LogCaptureFixture):
    db = MagicMock()

    with patch("services.common.get_server_config", new=AsyncMock()) as mock_get:
        assert await get_embed_color(db=db, guild_id=None) == DEFAULT_EMBED_COLOR.hex_value
    mock_get.assert_not_awaited()

    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD)
    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)) as mock_get:
        assert await get_embed_color(db=db, guild_id=111) == EmbedColor.GOLD.hex_value
    mock_get.assert_awaited_once_with(db=db, server_id="111")

    with (
        caplog.at_level(logging.WARNING),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        assert await get_embed_color(db=db, guild_id=111) == DEFAULT_EMBED_COLOR.hex_value
    assert "Failed to load server config embed color for server 111" in caplog.text


async def test_authorize_server_admin_checks_roles_fallback_and_propagates_load_errors():
    db = MagicMock()
    role_config = ServerConfig(server_id="111", admin_role_ids=["999"], embed_color=EmbedColor.PURPLE)

    admin_member = _make_member(roles=[999])
    non_admin_member = _make_member(roles=[123], permissions=discord.Permissions(moderate_members=True))

    with patch("services.common.get_server_config", new=AsyncMock(return_value=role_config)) as mock_get:
        loaded = await authorize_server_admin(db=db, guild_id=111, user=admin_member)
        assert loaded == role_config
        mock_get.assert_awaited_once_with(db=db, server_id="111")

        with pytest.raises(AdminPermissionError):
            await authorize_server_admin(db=db, guild_id=111, user=non_admin_member)

    # Empty admin_role_ids falls back to Discord moderation/admin permissions
    default_config = ServerConfig(server_id="111", admin_role_ids=[])
    mod_member = _make_member(roles=[], permissions=discord.Permissions(moderate_members=True))
    plain_member = _make_member(roles=[999], permissions=discord.Permissions.none())

    with patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)):
        assert await authorize_server_admin(db=db, guild_id=111, user=mod_member) == default_config
        with pytest.raises(AdminPermissionError):
            await authorize_server_admin(db=db, guild_id=111, user=plain_member)

    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db timeout"))),
        pytest.raises(RuntimeError, match="db timeout"),
    ):
        await authorize_server_admin(db=db, guild_id=111, user=admin_member)


def test_is_role_at_or_above_supports_mocks_and_real_role_comparison():
    low = MagicMock(spec=discord.Role, position=2, id=10)
    mid = MagicMock(spec=discord.Role, position=5, id=20)
    low.__ge__ = lambda self, other: self.position >= other.position
    mid.__ge__ = lambda self, other: self.position >= other.position

    assert is_role_at_or_above(role=mid, other=low) is True
    assert is_role_at_or_above(role=mid, other=mid) is True
    assert is_role_at_or_above(role=low, other=mid) is False
