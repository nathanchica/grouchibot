import asyncio
import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import SimpleNamespace
from typing import Annotated, Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pydantic import BeforeValidator, TypeAdapter, ValidationError
from pydantic_core import PydanticCustomError

from data.common.validators import DataInputModel
from data.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor
from services.common import (
    AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS,
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS,
    DEFAULT_TIMEOUT_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
    authorize_server_admin,
    check_user_restriction,
    check_user_timeout_only,
    extract_int_ctx,
    extract_optional_int_ctx,
    extract_optional_str_ctx,
    extract_str_ctx,
    get_embed_color,
    is_role_at_or_above,
    map_pydantic_validation_error,
    validate_field_with_adapter,
)
from services.errors import (
    AdminPermissionError,
    RestrictionVerificationError,
    ServerConfigLookupError,
    ServiceError,
    TimeoutLookupError,
)
from tests.factories import make_server_config, make_user_timeout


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
    with patch("services.common.get_server_config", new=AsyncMock()) as mock_get:
        assert await get_embed_color(guild_id=None) == DEFAULT_EMBED_COLOR.hex_value
    mock_get.assert_not_awaited()

    config = make_server_config(server_id=111, embed_color=EmbedColor.GOLD)
    with patch("services.common.get_server_config", new=AsyncMock(return_value=config)) as mock_get:
        assert await get_embed_color(guild_id=111) == EmbedColor.GOLD.hex_value
    mock_get.assert_awaited_once_with(server_id=111)

    with (
        caplog.at_level(logging.WARNING),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        assert await get_embed_color(guild_id=111) == DEFAULT_EMBED_COLOR.hex_value
    assert "Failed to load server config embed color for server 111" in caplog.text


async def test_authorize_server_admin_checks_roles_fallback_and_propagates_load_errors():
    role_config = make_server_config(server_id=111, admin_role_ids=[999], embed_color=EmbedColor.PURPLE)

    admin_member = _make_member(roles=[999])
    non_admin_member = _make_member(roles=[123], permissions=discord.Permissions(moderate_members=True))

    with patch("services.common.get_server_config", new=AsyncMock(return_value=role_config)) as mock_get:
        loaded = await authorize_server_admin(guild_id=111, user=admin_member)
        assert loaded == role_config
        mock_get.assert_awaited_once_with(server_id=111)

        with pytest.raises(AdminPermissionError):
            await authorize_server_admin(guild_id=111, user=non_admin_member)

    # Empty admin_role_ids falls back to Discord moderation/admin permissions
    default_config = make_server_config(server_id=111, admin_role_ids=[])
    mod_member = _make_member(roles=[], permissions=discord.Permissions(moderate_members=True))
    plain_member = _make_member(roles=[999], permissions=discord.Permissions.none())

    with patch("services.common.get_server_config", new=AsyncMock(return_value=default_config)):
        assert await authorize_server_admin(guild_id=111, user=mod_member) == default_config
        with pytest.raises(AdminPermissionError):
            await authorize_server_admin(guild_id=111, user=plain_member)

    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db timeout"))),
        pytest.raises(RuntimeError, match="db timeout"),
    ):
        await authorize_server_admin(guild_id=111, user=admin_member)


def test_is_role_at_or_above_supports_mocks_and_real_role_comparison():
    low = MagicMock(spec=discord.Role, position=2, id=10)
    mid = MagicMock(spec=discord.Role, position=5, id=20)
    low.__ge__ = lambda self, other: self.position >= other.position
    mid.__ge__ = lambda self, other: self.position >= other.position

    assert is_role_at_or_above(role=mid, other=low) is True
    assert is_role_at_or_above(role=mid, other=mid) is True
    assert is_role_at_or_above(role=low, other=mid) is False

    # Exercise the TypeError fallback when role mocks do not define rich ordering (__ge__).
    plain_low = MagicMock(spec=discord.Role, position=2, id=10)
    plain_mid = MagicMock(spec=discord.Role, position=5, id=20)
    assert is_role_at_or_above(role=plain_mid, other=plain_low) is True
    assert is_role_at_or_above(role=plain_mid, other=plain_mid) is True
    assert is_role_at_or_above(role=plain_low, other=plain_mid) is False

    ns_low: Any = SimpleNamespace(position=2)
    ns_mid: Any = SimpleNamespace(position=5)
    assert is_role_at_or_above(role=ns_mid, other=ns_low) is True
    assert is_role_at_or_above(role=ns_low, other=ns_mid) is False


async def test_check_user_restriction_precedence_preloaded_config_and_errors():
    expires_at = datetime.now(UTC) + timedelta(minutes=15)
    timeout = make_user_timeout(server_id=111, user_id=222, moderator_id=333, expires_at=expires_at)

    # Outside guild returns None without DB calls
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock()) as mock_to,
    ):
        assert await check_user_restriction(guild_id=None, user=222) is None
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()

    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_restriction(guild_id=111, user=object())
    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_restriction(guild_id=111, user=True)

    # Non-int .id attributes (e.g. strings, floats, or unconfigured MagicMock) fail closed.
    unconfigured_user = MagicMock(spec=discord.User)
    bad_user_guild = MagicMock(spec=discord.Guild)
    bad_user_guild.id = 111
    bad_user_guild.fetch_member = AsyncMock()
    for bad_user in (SimpleNamespace(id=12.5), SimpleNamespace(id="222"), SimpleNamespace(id="²"), unconfigured_user):
        with pytest.raises(RestrictionVerificationError):
            await check_user_restriction(
                guild_id=111,
                user=bad_user,
                config=make_server_config(server_id=111, blocked_role_ids=[777]),
                guild=bad_user_guild,
            )
    bad_user_guild.fetch_member.assert_not_awaited()

    # Unblocked, non-timed-out member returns None
    member = _make_member(roles=[555], permissions=discord.Permissions(administrator=True))
    member.id = 222
    cfg_blocked = make_server_config(server_id=111, blocked_role_ids=[777])
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(guild_id=111, user=member) is None

    # Active timeout when not role-blocked returns timeout restriction
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=timeout)),
    ):
        res_to = await check_user_restriction(guild_id=111, user=member)
    assert res_to == TimeoutRestriction(expires_at=expires_at)

    # Blocked role takes precedence over active timeout AND overrides Discord admin permissions
    blocked_admin = _make_member(roles=[777], permissions=discord.Permissions(administrator=True))
    blocked_admin.id = 222
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=timeout)),
    ):
        res_blocked = await check_user_restriction(guild_id=111, user=blocked_admin)
    assert res_blocked == BlockedRoleRestriction()

    # Preloaded config skips get_server_config and short-circuits timeout lookup when role-blocked
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock()) as mock_to,
    ):
        res_preloaded = await check_user_restriction(guild_id=111, user=blocked_admin, config=cfg_blocked)
    assert res_preloaded == BlockedRoleRestriction()
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()

    # Preloaded config still checks timeout when not role-blocked
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=timeout)) as mock_to,
    ):
        res_preloaded_to = await check_user_restriction(guild_id=111, user=member, config=cfg_blocked)
    assert res_preloaded_to == TimeoutRestriction(expires_at=expires_at)
    mock_cfg.assert_not_awaited()
    mock_to.assert_awaited_once()

    # Lookup failures wrap and propagate as ServerConfigLookupError / TimeoutLookupError
    with (
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("cfg err"))),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(ServerConfigLookupError),
    ):
        await check_user_restriction(guild_id=111, user=member)

    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(side_effect=RuntimeError("to err"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_restriction(guild_id=111, user=member)


async def test_check_user_restriction_resolves_and_refreshes_member_roles_only_when_blocklist_configured():
    cfg_blocked = make_server_config(server_id=111, blocked_role_ids=[777])
    cfg_empty = make_server_config(server_id=111, blocked_role_ids=[])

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
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(guild_id=111, user=plain_user, guild=guild) == BlockedRoleRestriction()
    guild.fetch_member.assert_awaited_once_with(222)

    guild.fetch_member = AsyncMock(return_value=allowed_member)
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert await check_user_restriction(guild_id=111, user=222, guild=guild) is None
    guild.fetch_member.assert_awaited_once_with(222)

    # refresh_member=True prefers live cached discord.Member with role data before falling back to REST
    stale_member = _make_member(roles=[555])
    stale_member.id = 222
    guild.get_member = MagicMock(return_value=blocked_member)
    guild.fetch_member = AsyncMock()
    with patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)):
        res = await check_user_restriction(
            guild_id=111,
            user=stale_member,
            config=cfg_blocked,
            guild=guild,
            refresh_member=True,
        )
    assert res == BlockedRoleRestriction()
    guild.fetch_member.assert_not_awaited()

    # refresh_member=True falls back to fetch_member when cache misses
    guild.get_member = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)):
        res = await check_user_restriction(
            guild_id=111,
            user=stale_member,
            config=cfg_blocked,
            guild=guild,
            refresh_member=True,
        )
    assert res == BlockedRoleRestriction()
    guild.fetch_member.assert_awaited_once_with(222)

    # On a chunked guild, a cache miss fails closed without calling fetch_member.
    guild.chunked = True
    guild.get_member = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock()
    with (
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(
            guild_id=111,
            user=plain_user,
            config=cfg_blocked,
            guild=guild,
        )
    guild.fetch_member.assert_not_awaited()

    # On a chunked guild, a cached member missing role data still falls back to fetch_member.
    partial_member = MagicMock(spec=discord.Member)
    partial_member.id = 222
    partial_member.roles = None
    partial_member._roles = None
    guild.get_member = MagicMock(return_value=partial_member)
    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)):
        res = await check_user_restriction(
            guild_id=111,
            user=plain_user,
            config=cfg_blocked,
            guild=guild,
        )
    assert res == BlockedRoleRestriction()
    guild.fetch_member.assert_awaited_once_with(222)
    guild.chunked = False

    # Missing guild, missing fetch_member, or fetch errors fail closed with RestrictionVerificationError
    with (
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(guild_id=111, user=plain_user, config=cfg_blocked, guild=None)

    no_fetcher_guild = MagicMock(spec=[])
    with (
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(guild_id=111, user=plain_user, config=cfg_blocked, guild=no_fetcher_guild)

    for fetch_err in (
        discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="Unknown Member"),
        discord.HTTPException(response=MagicMock(status=500, reason="Server Error"), message="Boom"),
    ):
        err_guild = MagicMock(spec=discord.Guild)
        err_guild.id = 111
        err_guild.fetch_member = AsyncMock(side_effect=fetch_err)
        with (
            patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
            pytest.raises(RestrictionVerificationError),
        ):
            await check_user_restriction(guild_id=111, user=plain_user, config=cfg_blocked, guild=err_guild)

    # Empty blocklist skips fetch_member completely even for plain_user / refresh_member=True
    idle_guild = MagicMock(spec=discord.Guild)
    idle_guild.id = 111
    idle_guild.fetch_member = AsyncMock()
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_empty)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await check_user_restriction(
                guild_id=111,
                user=plain_user,
                guild=idle_guild,
                refresh_member=True,
            )
            is None
        )
    idle_guild.fetch_member.assert_not_awaited()


async def test_restriction_timeout_defaults_and_warning_logging(caplog: pytest.LogCaptureFixture):
    assert DEFAULT_SERVER_CONFIG_LOOKUP_SECONDS == 2.0
    assert DEFAULT_TIMEOUT_LOOKUP_SECONDS == 2.0
    assert AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS == 0.75
    assert COLD_START_RESTRICTION_LOOKUP_SECONDS == 10.0

    member = _make_member(roles=[555], permissions=discord.Permissions.none())
    member.id = 222

    # log_timeout_as_warning=True logs TimeoutError at WARNING without traceback and raises LookupError
    with (
        caplog.at_level(logging.WARNING, logger="services.common"),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=TimeoutError("cold"))),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(ServerConfigLookupError),
    ):
        await check_user_restriction(
            guild_id=111,
            user=member,
            timeout=0.05,
            log_timeout_as_warning=True,
        )
    assert any(
        rec.levelno == logging.WARNING and rec.exc_info is None and "Timed out loading server config" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="services.common"),
        patch("services.common.get_server_config", new=AsyncMock(return_value=make_server_config(server_id=111))),
        patch("services.common.get_user_timeout", new=AsyncMock(side_effect=TimeoutError("cold"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_restriction(
            guild_id=111,
            user=member,
            timeout=0.05,
            log_timeout_as_warning=True,
        )
    assert any(
        rec.levelno == logging.WARNING and rec.exc_info is None and "Timed out checking active timeout" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="services.common"),
        patch("services.common.get_server_config", new=AsyncMock(return_value=make_server_config(server_id=111))),
        patch("services.common.get_user_timeout", new=AsyncMock(side_effect=TimeoutError("cold"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_restriction(
            guild_id=111,
            user=member,
            timeout=0.05,
            log_timeout_as_warning=True,
        )
    assert any(
        rec.levelno == logging.WARNING and rec.exc_info is None and "Timed out checking active timeout" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    # Slow guild.fetch_member fallback is also bounded by `timeout` and fails closed with RestrictionVerificationError
    caplog.clear()
    cfg_blocked = make_server_config(server_id=111, blocked_role_ids=[777])
    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222
    slow_guild = MagicMock(spec=discord.Guild)
    slow_guild.id = 111
    blocker = asyncio.Event()

    async def slow_fetch(_user_id: int) -> discord.Member:
        await blocker.wait()
        return member

    slow_guild.fetch_member = slow_fetch
    with (
        caplog.at_level(logging.WARNING, logger="services.common"),
        patch("services.common.get_server_config", new=AsyncMock(return_value=cfg_blocked)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
        pytest.raises(RestrictionVerificationError),
    ):
        await check_user_restriction(
            guild_id=111,
            user=plain_user,
            guild=slow_guild,
            timeout=0.02,
            log_timeout_as_warning=True,
        )
    assert any(
        rec.levelno == logging.WARNING and rec.exc_info is None and "Failed to fetch guild member 222" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)


async def test_check_user_timeout_only_bypasses_blocked_roles_and_enforces_timeouts(
    caplog: pytest.LogCaptureFixture,
):
    expires_at = datetime.now(UTC) + timedelta(minutes=15)
    timeout = make_user_timeout(server_id=111, user_id=222, moderator_id=333, expires_at=expires_at)

    # Outside a guild returns None with zero DB lookups
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock()) as mock_to,
    ):
        assert await check_user_timeout_only(guild_id=None, user=222) is None
    mock_cfg.assert_not_awaited()
    mock_to.assert_not_awaited()

    # Invalid user IDs fail loudly / fail closed matching check_user_restriction
    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_timeout_only(guild_id=111, user=object())
    with pytest.raises(ValueError, match="user must provide an id"):
        await check_user_timeout_only(guild_id=111, user=True)
    with pytest.raises(RestrictionVerificationError):
        await check_user_timeout_only(guild_id=111, user=SimpleNamespace(id="222"))

    # Blocked role without an active timeout returns None and never loads server config
    blocked_member = _make_member(roles=[777])
    blocked_member.id = 222
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)) as mock_to,
    ):
        assert await check_user_timeout_only(guild_id=111, user=blocked_member) is None
    mock_cfg.assert_not_awaited()
    mock_to.assert_awaited_once()

    # Active timeout is enforced for blocked members and raw integer user IDs alike
    with (
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=timeout)),
    ):
        assert await check_user_timeout_only(guild_id=111, user=blocked_member) == TimeoutRestriction(
            expires_at=expires_at
        )
        assert await check_user_timeout_only(guild_id=111, user=222) == TimeoutRestriction(expires_at=expires_at)
    mock_cfg.assert_not_awaited()

    # Timeout lookup errors log WARNING without traceback when log_timeout_as_warning=True
    with (
        caplog.at_level(logging.WARNING, logger="services.common"),
        patch("services.common.get_user_timeout", new=AsyncMock(side_effect=TimeoutError("cold"))),
        pytest.raises(TimeoutLookupError),
    ):
        await check_user_timeout_only(
            guild_id=111,
            user=222,
            timeout=0.05,
            log_timeout_as_warning=True,
        )
    assert any(
        rec.levelno == logging.WARNING and rec.exc_info is None and "Timed out checking active timeout" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_pydantic_ctx_extractors_and_validation_helpers():
    class _ErrCode(StrEnum):
        BAD_A = "bad_a"
        BAD_B = "bad_b"

    class _FakeError(ServiceError[_ErrCode, str]):
        pass

    ctx: dict[str, object] = {
        "n": 7,
        "flag": True,
        "none_val": None,
        "bad_num": "nope",
        "label": "hi",
        "bad_str": 123,
    }
    assert extract_int_ctx(ctx=ctx, key="n", default=1) == 7
    assert extract_int_ctx(ctx=ctx, key="flag", default=1) == 1
    assert extract_int_ctx(ctx=ctx, key="missing", default=9) == 9

    assert extract_optional_int_ctx(ctx=ctx, key="missing", default=5) == 5
    assert extract_optional_int_ctx(ctx=ctx, key="none_val", default=5) is None
    assert extract_optional_int_ctx(ctx=ctx, key="n", default=5) == 7
    assert extract_optional_int_ctx(ctx=ctx, key="flag", default=5) == 5
    assert extract_optional_int_ctx(ctx=ctx, key="bad_num", default=5) == 5

    assert extract_str_ctx(ctx=ctx, key="label", default="fallback") == "hi"
    assert extract_str_ctx(ctx=ctx, key="bad_str", default="fallback") == "fallback"
    assert extract_str_ctx(ctx=ctx, key="missing") == ""
    assert extract_optional_str_ctx(ctx=ctx, key="label") == "hi"
    assert extract_optional_str_ctx(ctx=ctx, key="bad_str") is None
    assert extract_optional_str_ctx(ctx=ctx, key="missing") is None

    def _check_val(val: object) -> str:
        if val == "a":
            raise PydanticCustomError("bad_a", "bad a", {"detail": "x"})
        if val == "b":
            raise PydanticCustomError("bad_b", "bad b", {"detail": "y"})
        if val == "bug":
            raise ValueError("unexpected")
        return str(val)

    field_type = Annotated[str, BeforeValidator(_check_val)]

    class _Model(DataInputModel):
        first: Annotated[str, BeforeValidator(_check_val)]
        second: Annotated[str, BeforeValidator(_check_val)]
        third: Annotated[str, BeforeValidator(_check_val)]

    def _map_entry(raw_type: str, err_ctx: object) -> _FakeError | None:
        detail = err_ctx.get("detail") if isinstance(err_ctx, dict) else None
        if raw_type == "bad_a":
            return _FakeError(code=_ErrCode.BAD_A, context=str(detail))
        if raw_type == "bad_b":
            return _FakeError(code=_ErrCode.BAD_B, context=str(detail))
        return None

    with pytest.raises(ValidationError) as multi_exc:
        _Model(first="b", second="a", third="b")
    mapped = map_pydantic_validation_error(error=multi_exc.value, map_entry=_map_entry)
    assert mapped is not None
    assert [(e.code, e.context) for e in mapped] == [(_ErrCode.BAD_B, "y"), (_ErrCode.BAD_A, "x")]

    with pytest.raises(ValidationError) as unmapped_exc:
        _Model(first="a", second="bug", third="ok")
    assert map_pydantic_validation_error(error=unmapped_exc.value, map_entry=_map_entry) is None

    adapter = TypeAdapter(field_type)
    assert (
        validate_field_with_adapter(
            adapter=adapter,
            value="ok",
            map_error=lambda err: map_pydantic_validation_error(error=err, map_entry=_map_entry),
        )
        == "ok"
    )
    with pytest.raises(_FakeError) as domain_exc:
        validate_field_with_adapter(
            adapter=adapter,
            value="a",
            map_error=lambda err: map_pydantic_validation_error(error=err, map_entry=_map_entry),
        )
    assert domain_exc.value.code is _ErrCode.BAD_A

    with pytest.raises(ValidationError):
        validate_field_with_adapter(
            adapter=adapter,
            value="bug",
            map_error=lambda err: map_pydantic_validation_error(error=err, map_entry=_map_entry),
        )
