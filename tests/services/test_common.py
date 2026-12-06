import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import AccessCheckLookupError
from db.models import ServerConfig, UserTimeout
from services.common import (
    UserAccessRestriction,
    authorize_server_admin,
    get_embed_color,
    get_user_access_restriction,
)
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


def test_user_access_restriction_validation() -> None:
    expires_at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert UserAccessRestriction(reason="timeout", expires_at=expires_at).expires_at == expires_at
    assert UserAccessRestriction(reason="blocked_role").expires_at is None

    with pytest.raises(ValueError, match="expires_at is required"):
        UserAccessRestriction(reason="timeout")

    with pytest.raises(ValueError, match="expires_at must be None"):
        UserAccessRestriction(reason="blocked_role", expires_at=expires_at)


async def test_get_user_access_restriction_validation_dm_and_config_paths() -> None:
    class NonBoolDb:
        def __bool__(self) -> bool:
            raise NotImplementedError("Database objects do not implement truth value testing or bool()")

    db = NonBoolDb()
    member = _make_member(roles=[555])
    member.id = 222

    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        await get_user_access_restriction(db=db, guild_id=111, user=member, timeout_seconds=0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Either user or user_id must be provided"):
        await get_user_access_restriction(db=db, guild_id=111)  # type: ignore[arg-type]

    # Outside a guild skips DB lookups entirely.
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_active_user_timeout", new=AsyncMock()) as mock_to,
        patch("services.common.fetch_active_timeout", new=AsyncMock()) as mock_fetch_to,
    ):
        assert await get_user_access_restriction(db=None, guild_id=None, user=member) is None
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()
    mock_fetch_to.assert_not_awaited()

    # Pre-loaded config short-circuits timeout lookup when user has a blocked role.
    blocked_cfg = ServerConfig(server_id="111", blocked_role_ids=["555"])
    with patch("services.common.fetch_active_timeout", new=AsyncMock()) as mock_fetch_to:
        res = await get_user_access_restriction(
            db=db,  # type: ignore[arg-type]
            guild_id=111,
            user=member,
            config=blocked_cfg,
        )
    assert res == UserAccessRestriction(reason="blocked_role")
    mock_fetch_to.assert_not_awaited()

    # Pre-loaded config falls back to timeout check when user does not hold a blocked role.
    open_cfg = ServerConfig(server_id="111", blocked_role_ids=["999"])
    expires = datetime.now(UTC) + timedelta(minutes=5)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires)
    with patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=timeout)) as mock_fetch_to:
        res = await get_user_access_restriction(
            db=db,  # type: ignore[arg-type]
            guild_id=111,
            user=member,
            config=open_cfg,
            timeout_seconds=1.5,
        )
    assert res == UserAccessRestriction(reason="timeout", expires_at=expires)
    mock_fetch_to.assert_awaited_once_with(db=db, guild_id=111, user_id=222, timeout_seconds=1.5)

    # user=None with config=None still checks server config; when blocked_role_ids is empty it checks timeout only.
    empty_cfg = ServerConfig(server_id="111", blocked_role_ids=[])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=empty_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await get_user_access_restriction(
                db=db,  # type: ignore[arg-type]
                guild_id=111,
                user_id=222,
            )
            is None
        )


async def test_get_user_access_restriction_concurrent_lookup_precedence_and_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class NonBoolDb:
        def __bool__(self) -> bool:
            raise NotImplementedError("Database objects do not implement truth value testing or bool()")

    db = NonBoolDb()
    member = _make_member(roles=[555])
    member.id = 222
    expires = datetime.now(UTC) + timedelta(minutes=10)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires)

    # Blocked role takes precedence over active timeout when both exist.
    blocked_cfg = ServerConfig(server_id="111", blocked_role_ids=["555"])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)) as mock_cfg,
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=timeout)) as mock_to,
    ):
        res = await get_user_access_restriction(
            db=db,  # type: ignore[arg-type]
            guild_id=111,
            user=member,
            timeout_seconds=None,
        )
    assert res == UserAccessRestriction(reason="blocked_role")
    mock_cfg.assert_awaited_once_with(db=db, server_id="111")
    mock_to.assert_awaited_once_with(db=db, server_id="111", user_id="222")

    # Timeout returned when no blocked role matches.
    open_cfg = ServerConfig(server_id="111", blocked_role_ids=["999"])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=open_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=timeout)),
    ):
        res = await get_user_access_restriction(db=db, guild_id=111, user=member)  # type: ignore[arg-type]
    assert res == UserAccessRestriction(reason="timeout", expires_at=expires)

    # Unrestricted returns None.
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=open_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await get_user_access_restriction(db=db, guild_id=111, user=member) is None  # type: ignore[arg-type]

    # Lookup failures and timeouts fail closed with AccessCheckLookupError.
    with (
        caplog.at_level(logging.WARNING),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(db=db, guild_id=111, user=member)  # type: ignore[arg-type]
    assert "Failed to verify user access restrictions for user 222 in server 111" in caplog.text

    async def slow_cfg(**_kwargs: object) -> ServerConfig:
        await asyncio.sleep(0.1)
        return open_cfg

    with (
        patch("services.common.get_server_config", new=slow_cfg),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(
            db=db,  # type: ignore[arg-type]
            guild_id=111,
            user=member,
            timeout_seconds=0.01,
        )

    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(db=db, guild_id=111, user_id=222)  # type: ignore[arg-type]


async def test_get_user_access_restriction_resolves_missing_member_role_data_and_cancels_sibling_tasks() -> None:
    db = MagicMock()
    blocked_cfg = ServerConfig(server_id="111", blocked_role_ids=["555"])
    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222
    blocked_member = _make_member(roles=[555])
    blocked_member.id = 222
    clean_member = _make_member(roles=[123])
    clean_member.id = 222

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild._state = MagicMock()
    guild._state.intents = discord.Intents.default()
    guild.get_member = MagicMock(return_value=clean_member)
    guild.fetch_member = AsyncMock(return_value=blocked_member)

    # Without Server Members intent, stale guild.get_member cache (e.g., voice cache) is ignored and REST fetch runs.
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
    ):
        res = await get_user_access_restriction(db=db, guild_id=111, guild=guild, user=plain_user)
    assert res == UserAccessRestriction(reason="blocked_role")
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_awaited_once_with(222)

    # With Server Members intent enabled, plain discord.User resolves via live guild.get_member without REST fetch.
    guild._state.intents = discord.Intents(members=True)
    guild.get_member = MagicMock(return_value=blocked_member)
    guild.fetch_member = AsyncMock()
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
    ):
        res = await get_user_access_restriction(db=db, guild_id=111, guild=guild, user=plain_user)
    assert res == UserAccessRestriction(reason="blocked_role")
    guild.get_member.assert_called_once_with(222)
    guild.fetch_member.assert_not_awaited()

    # Pre-loaded config + user=None resolves via guild.fetch_member and returns clean/timeout when allowed.
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=clean_member)
    expires = datetime.now(UTC) + timedelta(minutes=5)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires)
    with patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=timeout)):
        res = await get_user_access_restriction(
            db=db,
            guild_id=111,
            guild=guild,
            user=None,
            user_id=222,
            config=blocked_cfg,
        )
    assert res == UserAccessRestriction(reason="timeout", expires_at=expires)
    guild.fetch_member.assert_awaited_once_with(222)

    # Fails closed when guild is None or fetch_member raises NotFound / HTTPException / TimeoutError.
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(db=db, guild_id=111, guild=None, user=plain_user)

    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Missing"), "missing"))
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(db=db, guild_id=111, guild=guild, user=plain_user)

    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500, reason="Err"), "fail"))
    with pytest.raises(AccessCheckLookupError):
        await get_user_access_restriction(
            db=db,
            guild_id=111,
            guild=guild,
            user=plain_user,
            config=blocked_cfg,
        )

    async def slow_fetch(_uid: int) -> discord.Member:
        await asyncio.sleep(0.1)
        return clean_member  # type: ignore[return-value]

    guild.fetch_member = slow_fetch
    with pytest.raises(AccessCheckLookupError):
        await get_user_access_restriction(
            db=db,
            guild_id=111,
            guild=guild,
            user=plain_user,
            config=blocked_cfg,
            timeout_seconds=0.01,
        )

    # TaskGroup cancels the sibling coroutine when one task fails.
    sibling_cancelled = False

    async def slow_timeout(**_kwargs: object) -> UserTimeout | None:
        nonlocal sibling_cancelled
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            sibling_cancelled = True
            raise
        return None

    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
        patch("services.common.get_active_user_timeout", new=slow_timeout),
        pytest.raises(AccessCheckLookupError),
    ):
        await get_user_access_restriction(db=db, guild_id=111, guild=guild, user=clean_member)
    assert sibling_cancelled is True
