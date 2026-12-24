import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.common.errors import DuplicateRecordError
from data.fame.constants import FameSource
from data.fame.types import FameMessageReactionResult
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
)
from services.errors import RestrictionVerificationError, TimeoutLookupError
from services.fame.errors import FameError
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    FameJoinReactionCheck,
    FameReplyReactionUpdate,
    get_reaction_fame_delta,
    load_reaction_server_config,
    matches_fame_join_emoji,
    record_fame_join_reaction,
    record_reaction_fame,
    resolve_fame_join_reaction,
    resolve_reaction_fame_delta,
)
from tests.factories import make_server_config


def test_get_reaction_fame_delta_matches_and_misses():
    assert timedelta(hours=24) == REACTION_FAME_MAX_AGE

    unconfigured = make_server_config(server_id=111)
    assert get_reaction_fame_delta(config=unconfigured, reaction_emoji="⭐") is None

    unicode_cfg = make_server_config(server_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="⭐") == 1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="⭐️") == 1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="👎") == -1
    assert get_reaction_fame_delta(config=unicode_cfg, reaction_emoji="🔥") is None

    heart_cfg = make_server_config(server_id=111, fame_emoji_id="❤️", defame_emoji_id="888")
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="❤") == 1
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="888") == -1
    assert get_reaction_fame_delta(config=heart_cfg, reaction_emoji="777") is None


async def test_load_reaction_server_config_and_matches_fame_join_emoji(caplog: pytest.LogCaptureFixture):
    cfg = make_server_config(server_id=111)
    with patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)):
        assert await load_reaction_server_config(server_id=111) is cfg

    with (
        caplog.at_level(logging.ERROR, logger="services.fame.reactions"),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(side_effect=RuntimeError("pg down"))),
    ):
        assert await load_reaction_server_config(server_id=111) is None
    assert "Failed to load server config for reaction fame in server 111" in caplog.text

    # Unset fame_emoji_id falls back to 👍
    unconfigured_cfg = make_server_config(server_id=111)
    assert matches_fame_join_emoji(config=unconfigured_cfg, reaction_emoji="👍")
    assert not matches_fame_join_emoji(config=unconfigured_cfg, reaction_emoji="⭐")

    # Unicode with VS16 normalization
    unicode_cfg = make_server_config(server_id=111, fame_emoji_id="⭐")
    assert matches_fame_join_emoji(config=unicode_cfg, reaction_emoji="⭐️")
    assert not matches_fame_join_emoji(config=unicode_cfg, reaction_emoji="👍")

    # Custom emoji: available, unavailable/missing fallback to 👍, and guild=None
    guild = MagicMock(spec=discord.Guild)
    available_emoji = MagicMock(spec=discord.Emoji)
    available_emoji.available = True
    unavailable_emoji = MagicMock(spec=discord.Emoji)
    unavailable_emoji.available = False
    guild.get_emoji = MagicMock(side_effect=lambda eid: {777: available_emoji, 888: unavailable_emoji}.get(eid))

    custom_ok_cfg = make_server_config(server_id=111, fame_emoji_id="777")
    assert matches_fame_join_emoji(config=custom_ok_cfg, reaction_emoji="777", guild=guild)
    assert not matches_fame_join_emoji(config=custom_ok_cfg, reaction_emoji="👍", guild=guild)

    # When guild is None, accept either the custom emoji ID or fallback 👍 so DB check can decide
    assert matches_fame_join_emoji(config=custom_ok_cfg, reaction_emoji="777", guild=None)
    assert matches_fame_join_emoji(config=custom_ok_cfg, reaction_emoji="👍", guild=None)
    assert not matches_fame_join_emoji(config=custom_ok_cfg, reaction_emoji="🔥", guild=None)

    custom_unavailable_cfg = make_server_config(server_id=111, fame_emoji_id="888")
    assert matches_fame_join_emoji(config=custom_unavailable_cfg, reaction_emoji="👍", guild=guild)
    assert not matches_fame_join_emoji(config=custom_unavailable_cfg, reaction_emoji="888", guild=guild)

    custom_missing_cfg = make_server_config(server_id=111, fame_emoji_id="999")
    assert matches_fame_join_emoji(config=custom_missing_cfg, reaction_emoji="👍", guild=guild)
    assert not matches_fame_join_emoji(config=custom_missing_cfg, reaction_emoji="999", guild=guild)


async def test_resolve_fame_join_reaction_checks_message_emoji_actor_targets_and_restrictions(
    caplog: pytest.LogCaptureFixture,
):
    pg_msg = SimpleNamespace(
        message_id=999,
        reply_message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reaction_emoji="⭐",
        emoji_display="⭐",
        join_count=0,
        target_ids=[333],
    )

    with (
        caplog.at_level(logging.ERROR),
        patch("services.fame.reactions.get_fame_message", new=AsyncMock(side_effect=RuntimeError("pg down"))),
    ):
        db_err = await resolve_fame_join_reaction(guild_id=111, message_id=999, user_id=444, reaction_emoji="⭐")
    assert db_err == FameJoinReactionCheck(status="error")
    assert "Failed to load tracked fame message 999" in caplog.text

    with patch("services.fame.reactions.get_fame_message", new=AsyncMock(return_value=None)):
        assert await resolve_fame_join_reaction(
            guild_id=111, message_id=999, user_id=444, reaction_emoji="⭐"
        ) == FameJoinReactionCheck(status="not_found")

    with patch("services.fame.reactions.get_fame_message", new=AsyncMock(return_value=pg_msg)):
        # Wrong guild
        assert await resolve_fame_join_reaction(
            guild_id=999, message_id=999, user_id=444, reaction_emoji="⭐"
        ) == FameJoinReactionCheck(status="ineligible")
        # Wrong / newly configured emoji on old tracked message
        assert await resolve_fame_join_reaction(
            guild_id=111, message_id=999, user_id=444, reaction_emoji="🔥"
        ) == FameJoinReactionCheck(status="ineligible")
        # Original actor
        assert await resolve_fame_join_reaction(
            guild_id=111, message_id=999, user_id=222, reaction_emoji="⭐"
        ) == FameJoinReactionCheck(status="ineligible")
        # Sole target
        assert await resolve_fame_join_reaction(
            guild_id=111, message_id=999, user_id=333, reaction_emoji="⭐"
        ) == FameJoinReactionCheck(status="ineligible")

    # Blocked role / timeout / verification error -> status="ineligible"
    for restriction_side_effect in (
        [BlockedRoleRestriction()],
        [TimeoutRestriction(expires_at=datetime.now(UTC) + timedelta(minutes=5))],
        TimeoutLookupError("err"),
        RestrictionVerificationError("fetch failed"),
    ):
        with (
            patch("services.fame.reactions.get_fame_message", new=AsyncMock(return_value=pg_msg)),
            patch("services.fame.reactions.check_user_restriction", new=AsyncMock(side_effect=restriction_side_effect)),
        ):
            res = await resolve_fame_join_reaction(
                guild_id=111,
                message_id=999,
                user_id=444,
                reaction_emoji="⭐️",
            )
        assert res == FameJoinReactionCheck(status="ineligible")

    # Party message allows target self-skip when actor is also in target_ids, and normalizes emoji variation selectors
    party_msg = SimpleNamespace(
        message_id=999,
        reply_message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reaction_emoji="⭐",
        emoji_display="⭐",
        join_count=0,
        target_ids=[222, 333],
    )
    reactor = MagicMock(spec=discord.Member, id=333)
    guild = MagicMock(spec=discord.Guild)
    cfg = make_server_config(server_id=111, fame_emoji_id="⭐")
    with (
        patch("services.fame.reactions.get_fame_message", new=AsyncMock(return_value=party_msg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check,
    ):
        ready = await resolve_fame_join_reaction(
            guild_id=111,
            message_id=999,
            user_id=333,
            reaction_emoji="⭐️",
            reactor=reactor,
            guild=guild,
            config=cfg,
        )
    assert ready == FameJoinReactionCheck(status="ready")
    mock_check.assert_awaited_once_with(
        guild_id=111,
        user=reactor,
        config=cfg,
        guild=guild,
        timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
    )


async def test_record_fame_join_reaction_outcomes_and_error_handling(caplog: pytest.LogCaptureFixture):
    pg_res = FameMessageReactionResult(
        applied=True,
        message_id=999,
        reply_message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )
    with patch("services.fame.reactions.record_fame_message_reaction", new=AsyncMock(return_value=pg_res)):
        update = await record_fame_join_reaction(guild_id=111, message_id=999, giver_id=444)
    assert update == FameReplyReactionUpdate(
        server_id=111,
        channel_id=555,
        reply_message_id=1000,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )

    no_reply_res = FameMessageReactionResult(
        applied=True,
        message_id=999,
        reply_message_id=None,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )
    with patch("services.fame.reactions.record_fame_message_reaction", new=AsyncMock(return_value=no_reply_res)):
        assert await record_fame_join_reaction(guild_id=111, message_id=999, giver_id=444) is None

    unapplied = FameMessageReactionResult(
        applied=False,
        message_id=999,
        reply_message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(),
        emoji_display="👍",
        join_count=2,
    )
    with patch("services.fame.reactions.record_fame_message_reaction", new=AsyncMock(return_value=unapplied)):
        assert await record_fame_join_reaction(guild_id=111, message_id=999, giver_id=333) is None

    for expected_err in (DuplicateRecordError("dup"), FameError.self_fame(action="raise")):
        with (
            caplog.at_level(logging.ERROR),
            patch(
                "services.fame.reactions.record_fame_message_reaction",
                new=AsyncMock(side_effect=expected_err),
            ),
        ):
            assert await record_fame_join_reaction(guild_id=111, message_id=999, giver_id=444) is None
    assert caplog.text == ""

    with (
        caplog.at_level(logging.ERROR),
        patch(
            "services.fame.reactions.record_fame_message_reaction",
            new=AsyncMock(side_effect=RuntimeError("pg write error")),
        ),
    ):
        assert await record_fame_join_reaction(guild_id=111, message_id=999, giver_id=444) is None
    assert "Failed to record fame join-in reaction on message 999 by user 444 in server 111" in caplog.text


async def test_resolve_reaction_fame_delta_handles_errors_restrictions_and_matches(caplog: pytest.LogCaptureFixture):
    cfg = make_server_config(server_id=111, fame_emoji_id="777", defame_emoji_id="👎")

    with (
        caplog.at_level(logging.ERROR, logger="services.fame.reactions"),
        patch("services.fame.reactions.get_server_config", new=AsyncMock(side_effect=RuntimeError("pg down"))),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock()) as mock_check,
    ):
        assert await resolve_reaction_fame_delta(server_id=111, user_id=222, reaction_emoji="777") is None
    mock_check.assert_not_awaited()
    assert any(
        rec.levelno == logging.ERROR and "Failed to load server config for reaction fame in server 111" in rec.message
        for rec in caplog.records
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock()) as mock_check,
    ):
        assert await resolve_reaction_fame_delta(server_id=111, user_id=222, reaction_emoji="🔥") is None
    mock_check.assert_not_awaited()

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(side_effect=TimeoutLookupError("err"))),
    ):
        assert await resolve_reaction_fame_delta(server_id=111, user_id=222, reaction_emoji="777") is None

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)),
        patch(
            "services.fame.reactions.check_user_restriction",
            new=AsyncMock(side_effect=RestrictionVerificationError("fetch failed")),
        ),
    ):
        assert await resolve_reaction_fame_delta(server_id=111, user_id=222, reaction_emoji="777") is None

    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    for restriction in (TimeoutRestriction(expires_at=expires_at), BlockedRoleRestriction()):
        with (
            patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)),
            patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=restriction)),
        ):
            assert await resolve_reaction_fame_delta(server_id=111, user_id=222, reaction_emoji="777") is None

    reactor = MagicMock(spec=discord.Member)
    reactor.id = 222
    guild = MagicMock(spec=discord.Guild)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check,
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
                guild=guild,
            )
            == 1
        )
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="👎",
                reactor=reactor,
                guild=guild,
            )
            == -1
        )
    assert mock_check.await_args is not None
    assert mock_check.await_args.kwargs["user"] is reactor
    assert mock_check.await_args.kwargs["guild"] is guild

    # Passing pre-loaded config skips get_server_config
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock()) as mock_get_cfg,
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
                guild=guild,
                config=cfg,
            )
            == 1
        )
    mock_get_cfg.assert_not_awaited()


async def test_resolve_reaction_fame_delta_fetches_member_or_fails_closed_when_blocklist_configured():
    blocked_cfg = make_server_config(server_id=111, fame_emoji_id="777", blocked_role_ids=[999])
    blocked_role = MagicMock(spec=discord.Role)
    blocked_role.id = 999
    allowed_role = MagicMock(spec=discord.Role)
    allowed_role.id = 555

    blocked_member = MagicMock(spec=discord.Member)
    blocked_member.id = 222
    blocked_member.roles = [blocked_role]

    allowed_member = MagicMock(spec=discord.Member)
    allowed_member.id = 222
    allowed_member.roles = [allowed_role]

    missing_guild = MagicMock(spec=discord.Guild)
    missing_guild.get_member.return_value = None
    missing_guild.fetch_member = AsyncMock(
        side_effect=discord.NotFound(
            response=MagicMock(status=404, reason="Not Found"),
            message="Unknown Member",
        )
    )
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=missing_guild,
            )
            is None
        )
    missing_guild.fetch_member.assert_awaited_once_with(222)

    guild = MagicMock(spec=discord.Guild)
    guild.get_member.return_value = blocked_member
    guild.fetch_member = AsyncMock()
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    guild.fetch_member.assert_not_awaited()

    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )
    guild.fetch_member.assert_awaited_once_with(222)

    guild.fetch_member = AsyncMock(return_value=allowed_member)
    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id=111,
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            == 1
        )
    guild.fetch_member.assert_awaited_once_with(222)


@pytest.mark.parametrize(
    ("delta", "expected_source", "patch_target", "expected_amount"),
    [
        (1, FameSource.FAME_REACTION, "increment_users_fame", 1),
        (-1, FameSource.DEFAME_REACTION, "decrement_users_fame", 1),
    ],
)
async def test_record_reaction_fame_persists_with_expected_source(
    delta: int,
    expected_source: FameSource,
    patch_target: str,
    expected_amount: int,
):
    with patch(f"services.fame.reactions.{patch_target}", new=AsyncMock()) as mock_mutate:
        await record_reaction_fame(
            server_id=111,
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=delta,
        )

    mock_mutate.assert_awaited_once()
    assert mock_mutate.await_args is not None
    kwargs = mock_mutate.await_args.kwargs
    assert kwargs["server_id"] == 111
    assert kwargs["giver_id"] == 222
    assert kwargs["receiver_ids"] == [333]
    assert kwargs["amount"] == expected_amount
    assert kwargs["source"] == expected_source
    assert kwargs["source_id"] == 999


async def test_record_reaction_fame_ignores_expected_errors_and_logs_unexpected(caplog: pytest.LogCaptureFixture):
    for expected_err in (DuplicateRecordError("dup"), FameError.self_fame(action="raise")):
        with (
            caplog.at_level(logging.ERROR),
            patch("services.fame.reactions.increment_users_fame", new=AsyncMock(side_effect=expected_err)),
        ):
            await record_reaction_fame(
                server_id=111,
                giver_id=222,
                receiver_id=333,
                message_id=999,
                delta=1,
            )
    assert caplog.text == ""

    with (
        caplog.at_level(logging.ERROR),
        patch(
            "services.fame.reactions.decrement_users_fame",
            new=AsyncMock(side_effect=RuntimeError("write error")),
        ),
    ):
        await record_reaction_fame(
            server_id=111,
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=-1,
        )
    assert "Failed to apply reaction fame (delta=-1) from user 222 to 333 in server 111" in caplog.text
