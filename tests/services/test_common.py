import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import ServerConfigLookupError, TimeoutLookupError
from db.models import ServerConfig, UserTimeout
from services.common import (
    UserRestriction,
    UserRestrictionKind,
    authorize_server_admin,
    check_user_restriction,
    get_embed_color,
    is_role_at_or_above,
)
from services.errors import AdminPermissionError, RestrictionVerificationError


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


async def test_get_embed_color_handles_none_configured_and_errors(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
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


async def test_authorize_server_admin_checks_roles_fallback_and_propagates_load_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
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


async def test_check_user_restriction_precedence_preloaded_config_and_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
    db = MagicMock()
    expires_at = datetime.now(UTC) + timedelta(minutes=15)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires_at)

    # Outside guild returns None without DB calls
    with (
        patch("services.common.fetch_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.fetch_active_timeout", new=AsyncMock()) as mock_to,
    ):
        assert await check_user_restriction(db=db, guild_id=None, user=222) is None
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()

    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_restriction(db=db, guild_id=111, user=object())
    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_restriction(db=db, guild_id=111, user=True)

    # Unblocked, non-timed-out member returns None
    member = _make_member(roles=[555], permissions=discord.Permissions(administrator=True))
    member.id = 222
    cfg_blocked = ServerConfig(server_id="111", blocked_role_ids=["777"])
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(db=db, guild_id=111, user=member) is None

    # Active timeout when not role-blocked returns timeout restriction
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=timeout)),
    ):
        res_to = await check_user_restriction(db=db, guild_id=111, user=member)
    assert res_to == UserRestriction(kind=UserRestrictionKind.TIMEOUT, expires_at=expires_at)

    # Blocked role takes precedence over active timeout AND overrides Discord admin permissions
    blocked_admin = _make_member(roles=[777], permissions=discord.Permissions(administrator=True))
    blocked_admin.id = 222
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=timeout)),
    ):
        res_blocked = await check_user_restriction(db=db, guild_id=111, user=blocked_admin)
    assert res_blocked == UserRestriction.blocked_role()

    # Preloaded config skips fetch_server_config and short-circuits timeout lookup when role-blocked
    with (
        patch("services.common.fetch_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.fetch_active_timeout", new=AsyncMock()) as mock_to,
    ):
        res_preloaded = await check_user_restriction(db=db, guild_id=111, user=blocked_admin, config=cfg_blocked)
    assert res_preloaded == UserRestriction.blocked_role()
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()

    # Preloaded config still checks timeout when not role-blocked
    with (
        patch("services.common.fetch_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=timeout)) as mock_to,
    ):
        res_preloaded_to = await check_user_restriction(db=db, guild_id=111, user=member, config=cfg_blocked)
    assert res_preloaded_to == UserRestriction.timeout(expires_at=expires_at)
    mock_cfg.assert_not_awaited()
    mock_to.assert_awaited_once()

    # Lookup failures propagate
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(side_effect=ServerConfigLookupError("cfg err"))),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(ServerConfigLookupError),
    ):
        await check_user_restriction(db=db, guild_id=111, user=member)

    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(side_effect=TimeoutLookupError("to err"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_restriction(db=db, guild_id=111, user=member)


async def test_check_user_restriction_resolves_and_refreshes_member_roles_only_when_blocklist_configured(
    monkeypatch: pytest.MonkeyPatch,
):
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "false")
    db = MagicMock()
    cfg_blocked = ServerConfig(server_id="111", blocked_role_ids=["777"])
    cfg_empty = ServerConfig(server_id="111", blocked_role_ids=[])

    blocked_member = _make_member(roles=[777])
    blocked_member.id = 222
    allowed_member = _make_member(roles=[555])
    allowed_member.id = 222

    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.fetch_member = AsyncMock(return_value=blocked_member)

    # User without role data (e.g. discord.User on edit or int user_id) triggers fetch_member and blocks
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(db=db, guild_id=111, user=plain_user, guild=guild) == (
            UserRestriction.blocked_role()
        )
    guild.fetch_member.assert_awaited_once_with(222)

    guild.fetch_member = AsyncMock(return_value=allowed_member)
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(db=db, guild_id=111, user=222, guild=guild) is None
    guild.fetch_member.assert_awaited_once_with(222)

    # refresh_member=True refreshes even when user is a Member with stale unblocked roles
    stale_member = _make_member(roles=[555])
    stale_member.id = 222
    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)):
        res = await check_user_restriction(
            db=db,
            guild_id=111,
            user=stale_member,
            config=cfg_blocked,
            guild=guild,
            refresh_member=True,
        )
    assert res == UserRestriction.blocked_role()
    guild.fetch_member.assert_awaited_once_with(222)

    # Missing guild, missing fetch_member, or fetch errors fail closed with RestrictionVerificationError
    with (
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(db=db, guild_id=111, user=plain_user, config=cfg_blocked, guild=None)

    no_fetcher_guild = MagicMock(spec=[])
    with (
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(db=db, guild_id=111, user=plain_user, config=cfg_blocked, guild=no_fetcher_guild)

    for fetch_err in (
        discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="Unknown Member"),
        discord.HTTPException(response=MagicMock(status=500, reason="Server Error"), message="Boom"),
    ):
        err_guild = MagicMock(spec=discord.Guild)
        err_guild.id = 111
        err_guild.fetch_member = AsyncMock(side_effect=fetch_err)
        with (
            patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
            pytest.raises(RestrictionVerificationError),
        ):
            await check_user_restriction(db=db, guild_id=111, user=plain_user, config=cfg_blocked, guild=err_guild)

    # Empty blocklist skips fetch_member completely even for plain_user / refresh_member=True
    idle_guild = MagicMock(spec=discord.Guild)
    idle_guild.id = 111
    idle_guild.fetch_member = AsyncMock()
    with (
        patch("services.common.fetch_server_config", new=AsyncMock(return_value=cfg_empty)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await check_user_restriction(
                db=db,
                guild_id=111,
                user=plain_user,
                guild=idle_guild,
                refresh_member=True,
            )
            is None
        )
    idle_guild.fetch_member.assert_not_awaited()


async def test_services_common_postgres_paths_and_fail_closed(monkeypatch: pytest.MonkeyPatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from data.config.constants import EmbedColor as PgEmbedColor
    from db.errors import ServerConfigLookupError, TimeoutLookupError
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "true")

    pg_cfg = SimpleNamespace(
        server_id=111,
        embed_color=PgEmbedColor.TEAL,
        admin_role_ids=[999],
        blocked_role_ids=[],
        party_divider_role_id=None,
        fame_emoji_id=None,
        defame_emoji_id=None,
    )
    with patch("services.common.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)):
        assert await get_embed_color(db=None, guild_id=111) == EmbedColor.TEAL.hex_value
        authorized = await authorize_server_admin(db=None, guild_id=111, user=_make_member(roles=[999]))
        assert authorized.embed_color is EmbedColor.TEAL

    expires = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    pg_timeout = SimpleNamespace(server_id=111, user_id=222, moderator_id=333, created_at=expires, expires_at=expires)
    with (
        patch("services.common.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(return_value=pg_timeout)),
    ):
        restriction = await check_user_restriction(db=None, guild_id=111, user=_make_member(roles=[]))
    assert restriction == UserRestriction.timeout(expires_at=expires)

    with (
        patch("services.common.pg_get_server_config", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(ServerConfigLookupError),
    ):
        await check_user_restriction(db=None, guild_id=111, user=_make_member(roles=[]))

    with (
        patch("services.common.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(side_effect=RuntimeError("boom"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_restriction(db=None, guild_id=111, user=_make_member(roles=[]))
