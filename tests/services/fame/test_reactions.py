import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.config.constants import EmbedColor as PgEmbedColor
from data.fame.types import FameMessageReactionResult
from db.constants import FameSource
from db.errors import TimeoutLookupError
from db.models import ServerConfig
from services.common import UserRestriction
from services.errors import RestrictionVerificationError
from services.fame.errors import FameError
from services.fame.reactions import (
    REACTION_FAME_MAX_AGE,
    FameReplyReactionCheck,
    FameReplyReactionUpdate,
    get_reaction_fame_delta,
    record_fame_reply_reaction,
    record_reaction_fame,
    resolve_fame_reply_reaction,
    resolve_reaction_fame_delta,
)


def _pg_config(
    *,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
    blocked_role_ids: list[int] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        server_id=111,
        embed_color=PgEmbedColor.AQUA,
        admin_role_ids=[],
        blocked_role_ids=[] if blocked_role_ids is None else blocked_role_ids,
        party_divider_role_id=None,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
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


async def test_resolve_fame_reply_reaction_checks_message_emoji_actor_targets_and_restrictions(
    caplog: pytest.LogCaptureFixture,
):
    pg_msg = SimpleNamespace(
        message_id=999,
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
        patch("services.fame.reactions.pg_get_fame_message", new=AsyncMock(side_effect=RuntimeError("pg down"))),
    ):
        db_err = await resolve_fame_reply_reaction(guild_id=111, message_id=999, user_id=444, reaction_emoji="⭐")
    assert db_err == FameReplyReactionCheck(is_fame_message=False, ready=False)
    assert "Failed to load tracked fame message 999" in caplog.text

    with patch("services.fame.reactions.pg_get_fame_message", new=AsyncMock(return_value=None)):
        assert await resolve_fame_reply_reaction(
            guild_id=111, message_id=999, user_id=444, reaction_emoji="⭐"
        ) == FameReplyReactionCheck(is_fame_message=False, ready=False)

    with patch("services.fame.reactions.pg_get_fame_message", new=AsyncMock(return_value=pg_msg)):
        # Wrong guild
        assert await resolve_fame_reply_reaction(
            guild_id=999, message_id=999, user_id=444, reaction_emoji="⭐"
        ) == FameReplyReactionCheck(is_fame_message=True, ready=False)
        # Wrong emoji
        assert await resolve_fame_reply_reaction(
            guild_id=111, message_id=999, user_id=444, reaction_emoji="🔥"
        ) == FameReplyReactionCheck(is_fame_message=True, ready=False)
        # Original actor
        assert await resolve_fame_reply_reaction(
            guild_id=111, message_id=999, user_id=222, reaction_emoji="⭐"
        ) == FameReplyReactionCheck(is_fame_message=True, ready=False)
        # Sole target
        assert await resolve_fame_reply_reaction(
            guild_id=111, message_id=999, user_id=333, reaction_emoji="⭐"
        ) == FameReplyReactionCheck(is_fame_message=True, ready=False)

    # Blocked role / timeout / verification error -> is_fame_message=True, ready=False
    for restriction_side_effect in (
        [UserRestriction.blocked_role()],
        [UserRestriction.timeout(expires_at=datetime.now(UTC) + timedelta(minutes=5))],
        TimeoutLookupError("err"),
        RestrictionVerificationError("fetch failed"),
    ):
        with (
            patch("services.fame.reactions.pg_get_fame_message", new=AsyncMock(return_value=pg_msg)),
            patch("services.fame.reactions.check_user_restriction", new=AsyncMock(side_effect=restriction_side_effect)),
        ):
            res = await resolve_fame_reply_reaction(
                guild_id=111,
                message_id=999,
                user_id=444,
                reaction_emoji="⭐️",
            )
        assert res == FameReplyReactionCheck(is_fame_message=True, ready=False)

    # Party message allows target self-skip when actor is also in target_ids, and normalizes emoji variation selectors
    party_msg = SimpleNamespace(
        message_id=999,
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
    with (
        patch("services.fame.reactions.pg_get_fame_message", new=AsyncMock(return_value=party_msg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check,
    ):
        ready = await resolve_fame_reply_reaction(
            guild_id=111,
            message_id=999,
            user_id=333,
            reaction_emoji="⭐️",
            reactor=reactor,
            guild=guild,
        )
    assert ready == FameReplyReactionCheck(is_fame_message=True, ready=True)
    mock_check.assert_awaited_once_with(
        db=None,
        guild_id=111,
        user=reactor,
        guild=guild,
        use_postgres=True,
    )


async def test_record_fame_reply_reaction_outcomes_and_error_handling(caplog: pytest.LogCaptureFixture):
    pg_res = FameMessageReactionResult(
        applied=True,
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )
    with patch("services.fame.reactions.pg_record_fame_message_reaction", new=AsyncMock(return_value=pg_res)):
        update = await record_fame_reply_reaction(guild_id=111, message_id=999, giver_id=444)
    assert update == FameReplyReactionUpdate(
        server_id=111,
        channel_id=555,
        message_id=999,
        actor_id=222,
        display_target_ids=(333,),
        emoji_display="👍",
        join_count=2,
    )

    unapplied = FameMessageReactionResult(
        applied=False,
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(),
        emoji_display="👍",
        join_count=2,
    )
    with patch("services.fame.reactions.pg_record_fame_message_reaction", new=AsyncMock(return_value=unapplied)):
        assert await record_fame_reply_reaction(guild_id=111, message_id=999, giver_id=333) is None

    for expected_err in (PgDuplicateRecordError("dup"), FameError.self_fame(action="raise")):
        with (
            caplog.at_level(logging.ERROR),
            patch(
                "services.fame.reactions.pg_record_fame_message_reaction",
                new=AsyncMock(side_effect=expected_err),
            ),
        ):
            assert await record_fame_reply_reaction(guild_id=111, message_id=999, giver_id=444) is None
    assert caplog.text == ""

    with (
        caplog.at_level(logging.ERROR),
        patch(
            "services.fame.reactions.pg_record_fame_message_reaction",
            new=AsyncMock(side_effect=RuntimeError("pg write error")),
        ),
    ):
        assert await record_fame_reply_reaction(guild_id=111, message_id=999, giver_id=444) is None
    assert "Failed to record fame reply reaction on message 999 by user 444 in server 111" in caplog.text


async def test_resolve_reaction_fame_delta_handles_errors_restrictions_and_matches(caplog: pytest.LogCaptureFixture):
    pg_cfg = _pg_config(fame_emoji_id="777", defame_emoji_id="👎")

    with (
        caplog.at_level(logging.ERROR, logger="services.fame.reactions"),
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(side_effect=RuntimeError("pg down"))),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock()) as mock_check,
    ):
        assert await resolve_reaction_fame_delta(server_id="111", user_id=222, reaction_emoji="777") is None
    mock_check.assert_not_awaited()
    assert any(
        rec.levelno == logging.ERROR and "Failed to load server config for reaction fame in server 111" in rec.message
        for rec in caplog.records
    )

    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock()) as mock_check,
    ):
        assert await resolve_reaction_fame_delta(server_id="111", user_id=222, reaction_emoji="🔥") is None
    mock_check.assert_not_awaited()

    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(side_effect=TimeoutLookupError("err"))),
    ):
        assert await resolve_reaction_fame_delta(server_id="111", user_id=222, reaction_emoji="777") is None

    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch(
            "services.fame.reactions.check_user_restriction",
            new=AsyncMock(side_effect=RestrictionVerificationError("fetch failed")),
        ),
    ):
        assert await resolve_reaction_fame_delta(server_id="111", user_id=222, reaction_emoji="777") is None

    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    for restriction in (UserRestriction.timeout(expires_at=expires_at), UserRestriction.blocked_role()):
        with (
            patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
            patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=restriction)),
        ):
            assert await resolve_reaction_fame_delta(server_id="111", user_id=222, reaction_emoji="777") is None

    reactor = MagicMock(spec=discord.Member)
    reactor.id = 222
    guild = MagicMock(spec=discord.Guild)
    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=pg_cfg)),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)) as mock_check,
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=reactor,
                guild=guild,
            )
            == 1
        )
        assert (
            await resolve_reaction_fame_delta(
                server_id="111",
                user_id=222,
                reaction_emoji="👎",
                reactor=reactor,
                guild=guild,
            )
            == -1
        )
    assert mock_check.await_args.kwargs["use_postgres"] is True
    assert mock_check.await_args.kwargs["user"] is reactor
    assert mock_check.await_args.kwargs["guild"] is guild


async def test_resolve_reaction_fame_delta_fetches_member_or_fails_closed_when_blocklist_configured():
    blocked_pg_cfg = _pg_config(fame_emoji_id="777", blocked_role_ids=[999])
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
    missing_guild.get_member.return_value = allowed_member
    missing_guild.fetch_member = AsyncMock(
        side_effect=discord.NotFound(
            response=MagicMock(status=404, reason="Not Found"),
            message="Unknown Member",
        )
    )
    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=blocked_pg_cfg)),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=missing_guild,
            )
            is None
        )
    missing_guild.fetch_member.assert_awaited_once_with(222)

    guild = MagicMock(spec=discord.Guild)
    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=blocked_pg_cfg)),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            is None
        )

    guild.fetch_member = AsyncMock(return_value=allowed_member)
    with (
        patch("services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=blocked_pg_cfg)),
        patch("services.common.pg_get_user_timeout", new=AsyncMock(return_value=None)),
    ):
        assert (
            await resolve_reaction_fame_delta(
                server_id="111",
                user_id=222,
                reaction_emoji="777",
                reactor=None,
                guild=guild,
            )
            == 1
        )


@pytest.mark.parametrize(
    ("delta", "expected_source", "patch_target", "expected_amount"),
    [
        (1, FameSource.FAME_REACTION, "pg_increment_users_fame", 1),
        (-1, FameSource.DEFAME_REACTION, "pg_decrement_users_fame", 1),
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
            server_id="111",
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=delta,
        )

    mock_mutate.assert_awaited_once()
    kwargs = mock_mutate.await_args.kwargs
    assert kwargs["server_id"] == "111"
    assert kwargs["giver_id"] == 222
    assert kwargs["receiver_ids"] == [333]
    assert kwargs["amount"] == expected_amount
    assert kwargs["source"] == expected_source.value
    assert kwargs["source_id"] == 999


async def test_record_reaction_fame_ignores_expected_errors_and_logs_unexpected(caplog: pytest.LogCaptureFixture):
    for expected_err in (PgDuplicateRecordError("dup"), FameError.self_fame(action="raise")):
        with (
            caplog.at_level(logging.ERROR),
            patch("services.fame.reactions.pg_increment_users_fame", new=AsyncMock(side_effect=expected_err)),
        ):
            await record_reaction_fame(
                server_id="111",
                giver_id=222,
                receiver_id=333,
                message_id=999,
                delta=1,
            )
    assert caplog.text == ""

    with (
        caplog.at_level(logging.ERROR),
        patch(
            "services.fame.reactions.pg_decrement_users_fame",
            new=AsyncMock(side_effect=RuntimeError("write error")),
        ),
    ):
        await record_reaction_fame(
            server_id="111",
            giver_id=222,
            receiver_id=333,
            message_id=999,
            delta=-1,
        )
    assert "Failed to apply reaction fame (delta=-1) from user 222 to 333 in server 111" in caplog.text
