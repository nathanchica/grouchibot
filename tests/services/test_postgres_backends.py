from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import discord
import pytest

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.common.errors import RoleOverlapError as PgRoleOverlapError
from data.config.constants import EmbedColor as PgEmbedColor
from data.fame.constants import FameCardAction as PgFameCardAction
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor, FameSource
from handlers.party.slash import handle_slash_party_alias_autocomplete
from services.config.actions import (
    reset_server_config,
    update_admin_roles,
    update_blocked_roles,
    update_embed_color,
    update_fame_emojis,
    update_party_divider_role,
)
from services.config.errors import ConfigError, ConfigErrorCode
from services.context import GuildContext
from services.errors import DATABASE_UNAVAILABLE_ERRORS, is_database_error
from services.fame.actions import (
    adjust_user_fame,
    execute_give_fame_button_click,
    prepare_give_fame_button_click,
    set_user_fame_as_admin,
)
from services.fame.common import SLASH_DROP_FAME, SLASH_RAISE_FAME, create_fame_card_safely, get_user_fame_summary
from services.fame.errors import FameError, FameErrorCode
from services.fame.mentions import execute_mention_fame, execute_mention_fame_board
from services.fame.reactions import record_reaction_fame, resolve_reaction_fame_delta
from services.timeout.actions import apply_user_timeout, cancel_timeout_for_user, list_server_timeouts
from utils.alerting import redact_sensitive_text, should_alert_log_record
from utils.experimentation import FeatureFlag
from utils.lock import KeyedAsyncLock
from views.common import ViewContext
from views.fame.card import GiveFameButton

NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _enable_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "true")


def _pg_config(
    *,
    embed_color: PgEmbedColor = PgEmbedColor.BLURPLE,
    admin_role_ids: list[int] | None = None,
    blocked_role_ids: list[int] | None = None,
    party_divider_role_id: int | None = None,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        server_id=111,
        embed_color=embed_color,
        admin_role_ids=[] if admin_role_ids is None else admin_role_ids,
        blocked_role_ids=[] if blocked_role_ids is None else blocked_role_ids,
        party_divider_role_id=party_divider_role_id,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
    )


def _admin_member(user_id: int = 10, *, role_ids: tuple[int, ...] = (20,)) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild_permissions = discord.Permissions(administrator=True)
    member.roles = [MagicMock(id=rid) for rid in role_ids]
    return member


async def test_config_actions_use_postgres_with_none_db() -> None:
    guild = MagicMock(spec=discord.Guild, id=111)
    bot_top = SimpleNamespace(id=500, position=10, is_default=lambda: False)
    guild.me = MagicMock(top_role=bot_top)
    divider = SimpleNamespace(id=400, position=5, is_default=lambda: False)
    ctx = GuildContext(db=None, guild_id=111, guild=guild, now=NOW)
    actor = _admin_member()

    with patch(
        "services.config.actions.pg_update_server_config",
        new=AsyncMock(return_value=_pg_config(embed_color=PgEmbedColor.BLUE)),
    ):
        updated = await update_embed_color(ctx=ctx, embed_color=EmbedColor.BLUE)
    assert updated.embed_color is EmbedColor.BLUE

    with (
        patch("services.config.actions.pg_get_server_config", new=AsyncMock(return_value=_pg_config())),
        patch(
            "services.config.actions.pg_update_server_config",
            new=AsyncMock(return_value=_pg_config(admin_role_ids=[20])),
        ),
    ):
        admin_cfg = await update_admin_roles(ctx=ctx, actor=actor, proposed_role_ids=["20"])
    assert admin_cfg.admin_role_ids == ["20"]

    non_holder_admin = _admin_member(role_ids=(99,))
    with (
        patch(
            "services.config.actions.pg_get_server_config", new=AsyncMock(return_value=_pg_config(admin_role_ids=[20]))
        ),
        patch("services.config.actions.pg_get_party_role_ids", new=AsyncMock(return_value=[30])),
    ):
        with pytest.raises(ConfigError) as exc_info:
            await update_blocked_roles(ctx=ctx, actor=non_holder_admin, proposed_role_ids=["30"])
        assert exc_info.value.code is ConfigErrorCode.BLOCKED_PARTY_ROLE

    with (
        patch(
            "services.config.actions.pg_get_server_config",
            new=AsyncMock(return_value=_pg_config(admin_role_ids=[20])),
        ),
        patch(
            "services.config.actions.pg_update_server_config",
            new=AsyncMock(side_effect=PgRoleOverlapError("overlap")),
        ),
    ):
        with pytest.raises(ConfigError) as overlap_exc:
            await update_blocked_roles(ctx=ctx, actor=non_holder_admin, proposed_role_ids=["20"])
        assert overlap_exc.value.code is ConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP

    with patch(
        "services.config.actions.pg_update_server_config",
        new=AsyncMock(return_value=_pg_config(party_divider_role_id=400, fame_emoji_id="🔥")),
    ) as mock_update_cfg:
        div_cfg = await update_party_divider_role(ctx=ctx, role=divider)
        assert div_cfg.party_divider_role_id == "400"
        emoji_cfg = await update_fame_emojis(ctx=ctx, fame_emoji_id="🔥", defame_emoji_id=None)
        assert emoji_cfg.fame_emoji_id == "🔥"
        reset_cfg = await reset_server_config(ctx=ctx, actor=actor)
        assert reset_cfg.embed_color is EmbedColor.BLURPLE
        assert mock_update_cfg.await_args.kwargs["embed_color"] == PgEmbedColor(DEFAULT_EMBED_COLOR.value)


async def test_timeout_actions_use_postgres_with_none_db() -> None:
    ctx = GuildContext(db=None, guild_id=111, now=NOW)
    pg_timeout = SimpleNamespace(
        server_id=111,
        user_id=222,
        moderator_id=10,
        created_at=NOW,
        expires_at=NOW + timedelta(minutes=30),
    )

    with patch("services.timeout.actions.pg_update_user_timeout", new=AsyncMock(return_value=pg_timeout)):
        applied = await apply_user_timeout(ctx=ctx, moderator=10, target=222, raw_duration="30m")
    assert applied.timeout.user_id == "222"

    with patch("services.timeout.actions.pg_delete_user_timeout", new=AsyncMock(return_value=pg_timeout)):
        canceled = await cancel_timeout_for_user(ctx=ctx, moderator=10, target=222)
    assert canceled.canceled is True

    with patch("services.timeout.actions.pg_get_user_timeouts", new=AsyncMock(return_value=[pg_timeout])):
        listed = await list_server_timeouts(ctx=ctx)
    assert len(listed) == 1
    assert listed[0].server_id == "111"


async def test_fame_services_use_postgres_with_none_db() -> None:
    ctx = GuildContext(db=None, guild_id=111, now=NOW)
    card_uuid = UUID("12345678-1234-5678-1234-567812345678")
    pg_card = SimpleNamespace(
        card_id=card_uuid,
        server_id=111,
        actor_id=10,
        target_ids=[20],
        action=PgFameCardAction.RAISE,
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
    )

    with (
        patch("services.fame.actions.pg_increment_users_fame", new=AsyncMock(return_value={20: 5})) as mock_inc,
        patch("services.fame.actions.get_embed_color", new=AsyncMock(return_value=0x123456)),
        patch("services.fame.actions.create_fame_card_safely", new=AsyncMock(return_value=card_uuid.hex)),
    ):
        res = await adjust_user_fame(ctx=ctx, actor=10, target=20, spec=SLASH_RAISE_FAME)
    assert res.new_totals == {"20": 5}
    assert res.card_id == card_uuid.hex
    mock_inc.assert_awaited_once()

    with (
        patch("services.fame.actions.pg_decrement_users_fame", new=AsyncMock(return_value={20: 4})) as mock_dec,
        patch("services.fame.actions.get_embed_color", new=AsyncMock(return_value=0x123456)),
    ):
        drop_res = await adjust_user_fame(ctx=ctx, actor=10, target=20, spec=SLASH_DROP_FAME)
    assert drop_res.new_totals == {"20": 4}
    assert mock_dec.await_args.kwargs["amount"] == 1

    with patch(
        "services.fame.actions.pg_increment_users_fame", new=AsyncMock(side_effect=PgDuplicateRecordError("dup"))
    ):
        with pytest.raises(FameError) as exc_info:
            await adjust_user_fame(ctx=ctx, actor=10, target=20, spec=SLASH_RAISE_FAME)
        assert exc_info.value.code is FameErrorCode.DUPLICATE_ACTION

    with (
        patch("services.fame.actions.authorize_server_admin", new=AsyncMock(return_value=_pg_config())),
        patch("services.fame.actions.pg_set_users_fame", new=AsyncMock(return_value={20: 99})),
    ):
        set_res = await set_user_fame_as_admin(ctx=ctx, actor=_admin_member(), target=20, new_fame=99)
    assert set_res.new_total == 99

    with patch("services.fame.common.pg_create_fame_card", new=AsyncMock(return_value=pg_card)):
        assert await create_fame_card_safely(ctx=ctx, actor_id="10", target_ids=["20"]) == card_uuid.hex

    with (
        patch(
            "services.fame.common.pg_get_user_fame_total", new=AsyncMock(return_value=SimpleNamespace(total_fame=12))
        ),
        patch("services.fame.common.get_embed_color", new=AsyncMock(return_value=0xABCDEF)),
    ):
        summary = await get_user_fame_summary(ctx=ctx, user=20)
    assert summary.total_fame == 12

    with (
        patch("services.fame.actions.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("services.fame.actions.pg_get_fame_card", new=AsyncMock(return_value=pg_card)),
    ):
        prep = await prepare_give_fame_button_click(
            ctx=ctx,
            card_id=card_uuid.hex,
            user=30,
            message_id=999,
            message_created_at=NOW,
        )
    assert prep.status == "ready"
    assert prep.context is not None

    with patch("services.fame.actions.pg_increment_users_fame", new=AsyncMock(return_value={20: 6})):
        click_res = await execute_give_fame_button_click(db=None, click=prep.context)
    assert click_res.eligible_target_ids == ("20",)

    # Mentions & Reactions
    mention_ctx = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        author=SimpleNamespace(id=10),
        bot=SimpleNamespace(db=None),
        message=SimpleNamespace(id=555),
    )
    target_member = MagicMock(spec=discord.Member, id=20, bot=False, system=False)
    with (
        patch("services.fame.mentions.pg_has_fame_transaction", new=AsyncMock(return_value=False)),
        patch(
            "services.fame.mentions.parse_fame_mention_args",
            new=AsyncMock(
                return_value=SimpleNamespace(success=True, targets=(target_member,), all_targets=(target_member,))
            ),
        ),
        patch("services.fame.mentions.pg_increment_users_fame", new=AsyncMock(return_value={20: 7})),
        patch(
            "services.fame.mentions.prepare_mention_reply_assets",
            new=AsyncMock(return_value=(0x111111, card_uuid.hex, None)),
        ),
    ):
        mention_res = await execute_mention_fame(
            db=None,
            mention_locks=KeyedAsyncLock(),
            context=mention_ctx,  # type: ignore[arg-type]
            args="<@20>",
            spec=SLASH_RAISE_FAME,
        )
    assert mention_res.status == "success"

    with (
        patch(
            "services.fame.common.pg_get_user_fame_totals",
            new=AsyncMock(
                return_value=UserFameTotalsPage(
                    entries=(UserFameTotalEntry(user_id=20, total_fame=7, delta=2),),
                    page=0,
                    page_size=25,
                    total_count=1,
                    total_pages=1,
                )
            ),
        ),
        patch("services.fame.mentions.get_embed_color", new=AsyncMock(return_value=0x111111)),
        patch("services.fame.mentions.resolve_display_names", new=AsyncMock(return_value={"20": "Hero"})),
    ):
        board_res = await execute_mention_fame_board(db=None, context=mention_ctx)  # type: ignore[arg-type]
    assert board_res.status == "success"
    assert board_res.page is not None
    assert board_res.page.entries[0].delta_7d == 2

    with (
        patch(
            "services.fame.reactions.pg_get_server_config", new=AsyncMock(return_value=_pg_config(fame_emoji_id="🔥"))
        ),
        patch("services.fame.reactions.check_user_restriction", new=AsyncMock(return_value=None)),
    ):
        assert await resolve_reaction_fame_delta(db=None, server_id="111", user_id=10, reaction_emoji="🔥") == 1

    with patch("services.fame.reactions.pg_increment_users_fame", new=AsyncMock(return_value={20: 8})) as mock_react:
        await record_reaction_fame(db=None, server_id="111", giver_id=10, receiver_id=20, message_id=777, delta=1)
    assert mock_react.await_args.kwargs["source"] == FameSource.FAME_REACTION.value


async def test_app_helpers_errors_and_redaction_cover_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    from data.common.errors import DatabaseUnavailableError as PgDatabaseUnavailableError

    pg_exc = PgDatabaseUnavailableError("pg down")
    assert isinstance(pg_exc, DATABASE_UNAVAILABLE_ERRORS)
    assert is_database_error(exc=pg_exc) is True

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:supersecret@db.internal:5432/prod")
    redacted = redact_sensitive_text(text="postgresql://app:pw123@host:5432/db")
    assert "pw123" not in redacted
    assert "[REDACTED]@" in redacted

    record = logging.LogRecord(
        name="data.party.executors",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="boom",
        args=(),
        exc_info=None,
    )
    assert should_alert_log_record(record=record) is True

    # ViewContext, GiveFameButton.from_custom_id, and party autocomplete allow db=None when Postgres enabled
    cmd_ctx = SimpleNamespace(bot=SimpleNamespace(db=None), author=SimpleNamespace(id=10), guild=None)
    vctx = ViewContext.from_command(context=cmd_ctx)  # type: ignore[arg-type]
    assert vctx.db is None

    interaction = SimpleNamespace(
        client=SimpleNamespace(db=None), user=SimpleNamespace(id=10), guild=None, guild_id=111
    )
    button = await GiveFameButton.from_custom_id(
        interaction,  # type: ignore[arg-type]
        SimpleNamespace(disabled=False),  # type: ignore[arg-type]
        __import__("re").match(r"fame:(?P<card_id>[0-9a-f]{32})", f"fame:{'a' * 32}"),
    )
    assert button.db is None

    with patch("handlers.party.slash.load_party_autocomplete_candidates", new=AsyncMock(return_value=[])) as mock_ac:
        choices = await handle_slash_party_alias_autocomplete(
            db=None,
            interaction=interaction,  # type: ignore[arg-type]
            current="",
            scope="all",
        )
    assert choices == []
    mock_ac.assert_awaited_once()
