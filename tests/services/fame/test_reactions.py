import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.constants import FameSource
from db.errors import DuplicateRecordError, TimeoutLookupError
from db.models import ServerConfig, UserTimeout
from services.fame.errors import FameError
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    get_reaction_fame_delta,
    record_reaction_fame,
    resolve_reaction_fame_delta,
)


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


async def test_resolve_reaction_fame_delta_handles_errors_timeouts_and_matches(caplog: pytest.LogCaptureFixture):
    db = MagicMock()
    config = ServerConfig(server_id="111", fame_emoji_id="777", defame_emoji_id="👎")

    with (
        caplog.at_level(logging.ERROR, logger="services.fame.reactions"),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(side_effect=RuntimeError("mongo down"))),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock()) as mock_timeout,
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="777") is None
    mock_timeout.assert_not_awaited()
    assert any(
        rec.levelno == logging.ERROR and "Failed to load server config for reaction fame in server 111" in rec.message
        for rec in caplog.records
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock()) as mock_timeout,
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="🔥") is None
    mock_timeout.assert_not_awaited()

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock(side_effect=TimeoutLookupError("err"))),
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="777") is None

    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="999",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="777") is None

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock(return_value=None)) as mock_timeout,
    ):
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="777") == 1
        assert await resolve_reaction_fame_delta(db=db, server_id="111", user_id=222, reaction_emoji="👎") == -1
    mock_timeout.assert_awaited_with(db=db, guild_id="111", user_id="222")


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

    for expected_err in (DuplicateRecordError("dup"), FameError.self_fame(action="raise")):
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
