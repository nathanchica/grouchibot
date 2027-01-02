import asyncio
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from sqlalchemy.exc import OperationalError

from command_docs.server_config import SERVER_CONFIG_COMMAND_DOCS
from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess
from data.server_config.models import ServerConfig
from domain.errors import AdminPermissionError
from domain.server_config.constants import EmbedColor
from handlers.common import (
    AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS,
    MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH,
    MAX_AUTOCOMPLETE_CHOICES,
    authorize_guild_admin_server_config,
    build_aliased_autocomplete_choices,
    build_autocomplete_choice,
    extract_namespace_user_id,
    get_command_metric_outcome,
    is_authorized_admin,
    is_mention_command_succeeded,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    reply_mention_usage,
    require_mention_guild,
    run_autocomplete_lookup,
    run_guild_autocomplete_lookup,
    truncate_autocomplete_label,
    validate_interaction_guild,
    validate_mention_guild,
)
from services.common import AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS
from tests.factories import make_server_config
from tests.handlers.helpers import assert_non_pinging_reply
from utils.constants import ADMIN_PERMISSION_ERROR, GUILD_ONLY_ERROR, SERVER_CONFIG_LOAD_ERROR

_UNSET = object()


def _make_context(*, guild: MagicMock | object | None = _UNSET) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    if guild is _UNSET:
        resolved_guild = MagicMock(spec=discord.Guild)
        resolved_guild.id = 111
        resolved_guild.me = MagicMock(spec=discord.Member)
        resolved_guild.me.display_name = "grouchibot"
        context.guild = resolved_guild
    else:
        context.guild = guild
    return context


def _make_bot(*, display_name: str = "grouchibot") -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.user = MagicMock(spec=discord.ClientUser)
    bot.user.display_name = display_name
    return bot


async def test_validate_interaction_guild():
    dm_interaction = MagicMock(spec=discord.Interaction)
    dm_interaction.guild = None
    dm_interaction.response = MagicMock()
    dm_interaction.response.send_message = AsyncMock()

    assert await validate_interaction_guild(interaction=dm_interaction) is False
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    guild_interaction = MagicMock(spec=discord.Interaction)
    guild_interaction.guild = MagicMock(spec=discord.Guild)
    guild_interaction.response = MagicMock()
    guild_interaction.response.send_message = AsyncMock()

    assert await validate_interaction_guild(interaction=guild_interaction) is True
    guild_interaction.response.send_message.assert_not_awaited()


async def test_require_mention_guild():
    dm_context = _make_context(guild=None)
    assert await require_mention_guild(context=dm_context) is None
    assert get_command_metric_outcome(target=dm_context) is MetricOutcome.REJECTED
    args, _kwargs = assert_non_pinging_reply(dm_context)
    assert args == (GUILD_ONLY_ERROR,)

    guild_context = _make_context()
    assert await require_mention_guild(context=guild_context) is guild_context.guild
    guild_context.reply.assert_not_awaited()


async def test_validate_mention_guild():
    dm_context = _make_context(guild=None)
    assert await validate_mention_guild(context=dm_context) is False
    args, _kwargs = assert_non_pinging_reply(dm_context)
    assert args == (GUILD_ONLY_ERROR,)

    guild_context = _make_context()
    assert await validate_mention_guild(context=guild_context) is True
    guild_context.reply.assert_not_awaited()


async def test_authorize_guild_admin_server_config_rejects_dm_before_service_call():
    context = _make_context(guild=None)

    with patch("handlers.common.authorize_server_admin", new=AsyncMock()) as mock_authorize:
        result = await authorize_guild_admin_server_config(context=context)

    assert result is None
    mock_authorize.assert_not_awaited()
    args, _kwargs = assert_non_pinging_reply(context)
    assert args == (GUILD_ONLY_ERROR,)


async def test_authorize_guild_admin_server_config_returns_config_when_authorized():
    context = _make_context()
    expected = make_server_config(server_id=111, embed_color=EmbedColor.GOLD, admin_role_ids=[999])

    with patch("handlers.common.authorize_server_admin", new=AsyncMock(return_value=expected)) as mock_authorize:
        result = await authorize_guild_admin_server_config(context=context)

    assert result is expected
    mock_authorize.assert_awaited_once_with(guild_id=111, user=context.author)
    context.reply.assert_not_awaited()


async def test_authorize_guild_admin_server_config_handles_permission_error():
    context = _make_context()

    with patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())):
        result = await authorize_guild_admin_server_config(context=context)

    assert result is None
    args, _kwargs = assert_non_pinging_reply(context)
    assert args == (ADMIN_PERMISSION_ERROR,)


@pytest.mark.parametrize(
    "db_error",
    [
        OperationalError("SELECT 1", {}, Exception("unreachable")),
        DatabaseUnavailableError("down"),
        TimeoutError("timed out"),
    ],
)
async def test_authorize_guild_admin_server_config_propagates_database_errors(db_error: Exception):
    context = _make_context()

    with (
        patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=db_error)),
        pytest.raises(type(db_error)) as exc_info,
    ):
        await authorize_guild_admin_server_config(context=context)

    assert exc_info.value is db_error
    context.reply.assert_not_awaited()


async def test_authorize_guild_admin_server_config_logs_and_replies_on_non_db_error(caplog: pytest.LogCaptureFixture):
    context = _make_context()

    with (
        caplog.at_level(logging.ERROR),
        patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=RuntimeError("bad config"))),
    ):
        result = await authorize_guild_admin_server_config(context=context)

    assert result is None
    args, _kwargs = assert_non_pinging_reply(context)
    assert args == (SERVER_CONFIG_LOAD_ERROR,)
    assert "Failed to load server config for server 111" in caplog.text


@pytest.mark.parametrize(("returned_config", "expected"), [(make_server_config(server_id=111), True), (None, False)])
async def test_is_authorized_admin(returned_config: ServerConfig | None, expected: bool):
    context = _make_context()

    with patch(
        "handlers.common.authorize_guild_admin_server_config", new=AsyncMock(return_value=returned_config)
    ) as mock_auth:
        result = await is_authorized_admin(context=context)

    assert result is expected
    mock_auth.assert_awaited_once_with(context=context)


async def test_reply_mention_usage_in_guild_and_dm():
    bot = _make_bot(display_name="GlobalBot")
    guild_context = _make_context()
    guild_context.guild.me.display_name = "GuildBot"

    with patch(
        "handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)
    ) as mock_color:
        await reply_mention_usage(bot=bot, context=guild_context, doc=SERVER_CONFIG_COMMAND_DOCS, command_path="config")

    mock_color.assert_awaited_once_with(guild_id=111)
    args, kwargs = assert_non_pinging_reply(guild_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.BLURPLE.hex_value
    assert embed.fields[0].name == "@GuildBot config"

    dm_context = _make_context(guild=None)
    with patch(
        "handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)
    ) as mock_dm_color:
        await reply_mention_usage(bot=bot, context=dm_context, doc=SERVER_CONFIG_COMMAND_DOCS, command_path="config")

    mock_dm_color.assert_awaited_once_with(guild_id=None)
    dm_args, dm_kwargs = assert_non_pinging_reply(dm_context)
    assert dm_args == ()
    dm_embed = dm_kwargs["embed"]
    assert isinstance(dm_embed, discord.Embed)
    assert dm_embed.fields[0].name == "@GlobalBot config"


async def test_reply_mention_usage_top_level_omits_command_path():
    bot = _make_bot(display_name="GlobalBot")
    guild_context = _make_context()
    guild_context.guild.me.display_name = "GuildBot"

    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.GREEN.hex_value)) as mock_color:
        await reply_mention_usage(bot=bot, context=guild_context, doc=SERVER_CONFIG_COMMAND_DOCS)

    mock_color.assert_awaited_once_with(guild_id=111)
    args, kwargs = assert_non_pinging_reply(guild_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.GREEN.hex_value
    assert embed.fields[0].name == "@GuildBot"
    assert embed.fields[0].value is not None and embed.fields[0].value.startswith("```\n@GuildBot\n")
    assert embed.fields[1].name == "@GuildBot show [view]"


async def test_reply_admin_group_usage_authorizes_and_uses_config_color():
    bot = _make_bot()
    unauthorized_context = _make_context()

    with (
        patch("handlers.common.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)),
        patch("handlers.common.get_embed_color", new=AsyncMock()) as mock_get_color,
    ):
        await reply_admin_group_usage(
            bot=bot,
            context=unauthorized_context,
            doc=SERVER_CONFIG_COMMAND_DOCS,
            command_path="config",
        )

    unauthorized_context.reply.assert_not_awaited()
    mock_get_color.assert_not_awaited()

    authorized_context = _make_context()
    authorized_context.guild.me.display_name = "CustomBot"
    config = make_server_config(server_id=111, embed_color=EmbedColor.GOLD, admin_role_ids=[999])

    with (
        patch("handlers.common.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)) as mock_auth,
        patch("handlers.common.get_embed_color", new=AsyncMock()) as mock_get_color,
    ):
        await reply_admin_group_usage(
            bot=bot,
            context=authorized_context,
            doc=SERVER_CONFIG_COMMAND_DOCS,
            command_path="config",
        )

    mock_auth.assert_awaited_once_with(context=authorized_context)
    mock_get_color.assert_not_awaited()
    args, kwargs = assert_non_pinging_reply(authorized_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert embed.fields[0].name == "@CustomBot config"


async def test_mention_command_succeeded_flag_and_reply_mention_usage_return_value():
    context = _make_context()
    assert is_mention_command_succeeded(context=context) is False

    mark_mention_command_succeeded(context=context)
    assert is_mention_command_succeeded(context=context) is True

    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    ctx_for_reply = _make_context()
    ctx_for_reply.reply = AsyncMock(return_value=sent_message)
    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)):
        returned = await reply_mention_usage(
            bot=bot,
            context=ctx_for_reply,
            doc=SERVER_CONFIG_COMMAND_DOCS,
            command_path="config",
        )
    assert returned is sent_message

    with (
        patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)),
        patch("handlers.common.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        failed = await reply_mention_usage(
            bot=bot,
            context=ctx_for_reply,
            doc=SERVER_CONFIG_COMMAND_DOCS,
            command_path="config",
        )
    assert failed is None


def test_extract_namespace_user_id():
    member = SimpleNamespace(id=555)
    for raw_value, expected in (
        (member, 555),
        (555, 555),
        (" 555 ", 555),
        (True, None),
        ("abc", None),
        ("   ", None),
        (None, None),
    ):
        ix = SimpleNamespace(namespace=SimpleNamespace(user=raw_value))
        assert extract_namespace_user_id(interaction=ix) == expected  # type: ignore[arg-type]

    assert extract_namespace_user_id(interaction=SimpleNamespace()) is None  # type: ignore[arg-type]
    custom_ix = SimpleNamespace(namespace=SimpleNamespace(target=777))
    assert extract_namespace_user_id(interaction=custom_ix, param_name="target") == 777  # type: ignore[arg-type]


async def test_run_autocomplete_lookup_timeout_error_and_ignored_exceptions(caplog: pytest.LogCaptureFixture):
    assert AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS == 1.25
    assert AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS + AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS <= 2.0
    test_logger = logging.getLogger("tests.handlers.test_common")

    def make_interaction() -> MagicMock:
        return MagicMock(spec=discord.Interaction)

    # 1. Success returns lookup result without recording an error outcome
    ok_ix = make_interaction()
    assert await run_autocomplete_lookup(
        interaction=ok_ix,
        lookup=asyncio.sleep(0, result=["a"]),
        log=test_logger,
        description="ok lookup",
    ) == ["a"]
    assert get_command_metric_outcome(target=ok_ix) is None

    # 2. Hanging lookup exceeds timeout -> cancels task, marks DB_ERROR, logs WARNING without traceback
    slow_ix = make_interaction()
    blocker = asyncio.Event()
    with caplog.at_level(logging.WARNING, logger="tests.handlers.test_common"):
        slow_res = await run_autocomplete_lookup(
            interaction=slow_ix,
            lookup=blocker.wait(),
            log=test_logger,
            description="slow items",
            timeout=0.01,
        )
    assert slow_res is None
    assert get_command_metric_outcome(target=slow_ix) is MetricOutcome.DB_ERROR
    timeout_records = [rec for rec in caplog.records if "Timed out loading slow items" in rec.message]
    assert len(timeout_records) == 1
    assert timeout_records[0].levelno == logging.WARNING
    assert timeout_records[0].exc_info is None
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    # 3. Ignored exceptions return None silently without marking an outcome
    ignored_ix = make_interaction()
    caplog.clear()

    async def raise_admin_perm() -> list[str]:
        raise AdminPermissionError()

    with caplog.at_level(logging.WARNING, logger="tests.handlers.test_common"):
        ignored_res = await run_autocomplete_lookup(
            interaction=ignored_ix,
            lookup=raise_admin_perm(),
            log=test_logger,
            description="ignored items",
            ignored_exceptions=(AdminPermissionError,),
        )
    assert ignored_res is None
    assert get_command_metric_outcome(target=ignored_ix) is None
    assert caplog.records == []

    # 4. Unexpected non-ignored exception marks ERROR and logs WARNING with traceback
    err_ix = make_interaction()

    async def raise_runtime() -> list[str]:
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="tests.handlers.test_common"):
        err_res = await run_autocomplete_lookup(
            interaction=err_ix,
            lookup=raise_runtime(),
            log=test_logger,
            description="failing items",
        )
    assert err_res is None
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.ERROR
    err_records = [rec for rec in caplog.records if "Failed to load failing items" in rec.message]
    assert len(err_records) == 1
    assert err_records[0].levelno == logging.WARNING
    assert err_records[0].exc_info is not None


async def test_shared_autocomplete_choice_and_guild_lookup_helpers():
    assert MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH == 100
    assert MAX_AUTOCOMPLETE_CHOICES == 25

    assert truncate_autocomplete_label(label="Short") == "Short"
    assert truncate_autocomplete_label(label="abc", max_length=1) == "…"
    capped = truncate_autocomplete_label(label="x" * 120)
    assert len(capped) == 100
    assert capped.endswith("…")
    with pytest.raises(ValueError, match="max_length must be positive"):
        truncate_autocomplete_label(label="abc", max_length=0)

    choice = build_autocomplete_choice(name="N" * 120, value="val")
    assert isinstance(choice, app_commands.Choice)
    assert len(choice.name) == 100
    assert choice.value == "val"

    @dataclass(frozen=True)
    class _StubEntry:
        alias: str
        name: str
        access: PartyAccess

    entries = [
        _StubEntry(alias="priv", name="Z" * 120, access=PartyAccess.PRIVATE),
        *[_StubEntry(alias=f"a{i}", name=f"Entry {i}", access=PartyAccess.PUBLIC) for i in range(30)],
    ]
    choices = build_aliased_autocomplete_choices(entries=entries)
    assert len(choices) == 25
    assert choices[0].name.startswith("priv 🔒 - ")
    assert len(choices[0].name) == 100
    assert choices[0].value == "priv"
    assert choices[1] == app_commands.Choice(name="a0 - Entry 0", value="a0")
    assert build_aliased_autocomplete_choices(entries=entries, limit=0) == []

    test_logger = logging.getLogger("tests.handlers.test_common")
    dm_ix = MagicMock(spec=discord.Interaction)
    dm_ix.guild = None
    dm_ix.guild_id = None
    loader_called = False

    async def _loader(ctx):
        nonlocal loader_called
        loader_called = True
        return [ctx.guild_id]

    assert (
        await run_guild_autocomplete_lookup(
            interaction=dm_ix,
            log=test_logger,
            description="dm test",
            loader=_loader,
        )
        is None
    )
    assert loader_called is False

    guild_ix = MagicMock(spec=discord.Interaction)
    guild_ix.guild = None
    guild_ix.guild_id = 321
    guild_ix.client = None
    assert await run_guild_autocomplete_lookup(
        interaction=guild_ix,
        log=test_logger,
        description=lambda ctx: f"server {ctx.guild_id}",
        loader=_loader,
    ) == [321]
