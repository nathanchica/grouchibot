import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from db.constants import FameSource
from db.errors import AccessCheckLookupError, DuplicateRecordError
from db.models import ServerConfig
from db.timeouts import DEFAULT_TIMEOUT_LOOKUP_SECONDS
from services.common import UserAccessRestriction
from services.fame.errors import SelfFameError
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    ReactionFameResolution,
    get_reaction_fame_delta,
    record_reaction_fame,
    resolve_reaction_fame_delta,
)


def _make_member(*, user_id: int = 222, role_ids: list[int] | None = None, bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = False
    member.roles = [MagicMock(id=rid) for rid in (role_ids or [])]
    return member


def test_get_reaction_fame_delta_matches_and_misses():
    assert timedelta(hours=24) == REACTION_FAME_MAX_AGE

    unconfigured = ServerConfig(server_id="111")
    assert get_reaction_fame_delta(config=unconfigured, reaction_emoji="⭐") is None

    unicode_cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="⭐") == 1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="⭐️") == 1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="👎") == -1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="🔥") is None

    heart_cfg = ServerConfig(server_id="111", fame_emoji_id="❤️", defame_emoji_id="888")
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="❤") == 1
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="888") == -1
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="777") is None


async def test_resolve_reaction_fame_delta_handles_errors_restrictions_and_matches(caplog: pytest.LogCaptureFixture):
    db = MagicMock()
    config = ServerConfig(server_id="111", fame_emoji_id="777", defame_emoji_id="👎")
    reactor = _make_member(user_id=222)

    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(side_effect=RuntimeError("mongo down"))),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock()) as mock_access,
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="777") is None
    mock_access.assert_not_awaited()
    assert "Failed to load server config for reaction fame in server 111" in caplog.text

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock()) as mock_access,
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="🔥") is None
    mock_access.assert_not_awaited()

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch(
            "services.fame.reactions.get_user_access_restriction",
            new=AsyncMock(side_effect=AccessCheckLookupError("err")),
        ),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
            )
            is None
        )

    active_timeout = UserAccessRestriction(
        reason="timeout",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock(return_value=active_timeout)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
            )
            is None
        )

    blocked_restriction = UserAccessRestriction(reason="blocked_role")
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock(return_value=blocked_restriction)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
            )
            is None
        )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_access,
    ):
        assert await resolve_reaction_fame_delta(
            db=db,
            server_id="111",
            user_id=222,
            reaction_emoji="777",
            reactor=reactor,
        ) == ReactionFameResolution(delta=1, reactor_verified=True)
        assert await resolve_reaction_fame_delta(
            db=db,
            server_id="111",
            user_id=222,
            reaction_emoji="👎",
            reactor=reactor,
        ) == ReactionFameResolution(delta=-1, reactor_verified=True)
    mock_access.assert_awaited_with(
        db=db,
        guild_id="111",
        guild=None,
        user=reactor,
        user_id=222,
        config=config,
    )


async def test_resolve_reaction_fame_delta_blocked_roles_member_resolution_and_fail_closed(
    caplog: pytest.LogCaptureFixture,
):
    db = MagicMock()
    blocked_cfg = ServerConfig(server_id="111", fame_emoji_id="777", blocked_role_ids=["999"])
    open_cfg = ServerConfig(server_id="111", fame_emoji_id="777", blocked_role_ids=[])

    # Empty blocked_role_ids + reactor=None does NOT call guild.get_member / fetch_member.
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.get_member = MagicMock()
    guild.fetch_member = AsyncMock()
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=open_cfg)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_access,
    ):
        assert await resolve_reaction_fame_delta(
            db=db,
            server_id="111",
            user_id=222,
            reaction_emoji="777",
            reactor=None,
            guild=guild,
        ) == ReactionFameResolution(delta=1, reactor_verified=False)
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_not_awaited()
    mock_access.assert_awaited_once_with(
        db=db,
        guild_id="111",
        guild=guild,
        user=None,
        user_id=222,
        config=open_cfg,
    )

    # Without Server Members intent, stale guild.get_member cache is ignored and REST fetch_member runs.
    stale_clean = _make_member(user_id=222, role_ids=[123])
    cached_blocked = _make_member(user_id=222, role_ids=[999])
    guild._state = MagicMock()
    guild._state.intents = discord.Intents.default()
    guild.get_member.return_value = stale_clean
    guild.fetch_member = AsyncMock(return_value=cached_blocked)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)) as mock_fetch_to,
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_awaited_once_with(222)
    mock_fetch_to.assert_not_awaited()

    # With Server Members intent enabled, uncached payload resolves via live guild.get_member without REST fetch.
    guild._state.intents = discord.Intents(members=True)
    guild.get_member.return_value = cached_blocked
    guild.fetch_member = AsyncMock()
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)) as mock_fetch_to,
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    guild.get_member.assert_called_once_with(222)
    guild.fetch_member.assert_not_awaited()
    mock_fetch_to.assert_not_awaited()

    # Bot member resolved via fetch_member is rejected before DB timeout lookup.
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=_make_member(user_id=222, bot=True))
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock()) as mock_access,
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    mock_access.assert_not_awaited()

    # Allowed uncached member resolved via fetch_member passes through with remaining timeout budget.
    fetched_clean = _make_member(user_id=222, role_ids=[123])
    guild.fetch_member = AsyncMock(return_value=fetched_clean)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_access,
    ):
        assert await resolve_reaction_fame_delta(
            db=db,
            server_id="111",
            user_id=222,
            reaction_emoji="777",
            reactor=None,
            guild=guild,
        ) == ReactionFameResolution(delta=1, reactor_verified=True)
    mock_access.assert_awaited_once()
    access_kwargs = mock_access.call_args.kwargs
    assert access_kwargs["db"] is db
    assert access_kwargs["guild_id"] == "111"
    assert access_kwargs["guild"] is guild
    assert access_kwargs["user"] is fetched_clean
    assert access_kwargs["user_id"] == 222
    assert access_kwargs["config"] == blocked_cfg
    assert 0 < access_kwargs["timeout_seconds"] <= DEFAULT_TIMEOUT_LOOKUP_SECONDS

    # Member resolution consuming the entire shared budget fails closed without invoking access lookup.
    async def budget_consuming_resolve(**_kwargs: object) -> discord.Member:
        await asyncio.sleep(0.02)
        return fetched_clean

    caplog.clear()
    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.reactions.DEFAULT_TIMEOUT_LOOKUP_SECONDS", 0.01),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.fame.reactions.get_user_access_restriction", new=AsyncMock()) as mock_access,
        patch("services.fame.reactions._resolve_reaction_member", new=budget_consuming_resolve),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    mock_access.assert_not_awaited()
    assert "Reaction access check timed out after resolving member 222 in server 111" in caplog.text

    # Plain discord.User passed as reactor when blocked_role_ids is non-empty also resolves member and fails closed.
    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 222
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=cached_blocked)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=plain_user,  # type: ignore[arg-type]
                guild=guild,
            )
            is None
        )
    guild.fetch_member.assert_awaited_once_with(222)

    # Unresolvable member (guild=None, NotFound, or HTTPException) fails closed when blocked_role_ids is non-empty.
    with patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=None,
            )
            is None
        )

    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "missing"))
    with patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )

    guild.fetch_member = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Server Error"), "fail")
    )
    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    assert "Failed to fetch member 222 in server 111 for reaction access check" in caplog.text

    # Slow fetch_member exceeding timeout and unexpected transport errors also fail closed silently.
    async def slow_fetch(_uid: int) -> discord.Member:
        await asyncio.sleep(0.1)
        return fetched_clean

    caplog.clear()
    guild.fetch_member = slow_fetch
    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.reactions.DEFAULT_TIMEOUT_LOOKUP_SECONDS", 0.01),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    assert "Failed to fetch member 222 in server 111 for reaction access check" in caplog.text

    caplog.clear()
    guild.fetch_member = AsyncMock(side_effect=OSError("connection reset"))
    with (
        caplog.at_level(logging.WARNING),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                db=db,
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    assert "Failed to fetch member 222 in server 111 for reaction access check" in caplog.text


@pytest.mark.parametrize(
    ("delta", "expected_source"),
    [
        (1, FameSource.FAME_REACTION),
        (-1, FameSource.DEFAME_REACTION),
    ],
)
async def test_record_reaction_fame_persists_with_expected_source(delta: int, expected_source: FameSource):
    db = MagicMock()

    with patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify:
        await record_reaction_fame(
            db=db,
            server_id="111",
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=delta,
        )

    mock_modify.assert_awaited_once_with(
        db=db,
        server_id="111",
        giver_id="222",
        receiver_id="333",
        amount=delta,
        source=expected_source,
        source_id="999",
    )


async def test_record_reaction_fame_ignores_expected_errors_and_logs_unexpected(caplog: pytest.LogCaptureFixture):
    db = MagicMock()

    for expected_err in (DuplicateRecordError("dup"), SelfFameError(action="raise")):
        with (
            caplog.at_level(logging.ERROR),
            patch("services.fame.reactions.modify_user_fame", new=AsyncMock(side_effect=expected_err)),
        ):
            await record_reaction_fame(
                db=db,
                server_id="111",
                giver_id=222,
                receiver_id=333,
                message_id=999,
                delta=1,
            )
    assert caplog.text == ""

    with (
        caplog.at_level(logging.ERROR),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock(side_effect=RuntimeError("write error"))),
    ):
        await record_reaction_fame(
            db=db,
            server_id="111",
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=-1,
        )
    assert "Failed to apply reaction fame (delta=-1) from user 222 to 333 in server 111" in caplog.text
