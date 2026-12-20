import asyncio
import logging
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from discord import app_commands
from discord.ext import commands
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from utils.alerting import (
    EMBED_COLOR_CRITICAL,
    EMBED_COLOR_ERROR,
    WEBHOOK_USER_AGENT,
    WEBHOOK_USERNAME,
    DiscordErrorAlertHandler,
    build_alert_embed_payload,
    build_alert_event,
    build_error_fingerprint,
    is_configured_alert_webhook_url,
    redact_sensitive_text,
    require_alert_webhook_url,
    should_alert_log_record,
)

VALID_WEBHOOK_URL = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789"


def _first_embed(payload: dict[str, object]) -> dict[str, Any]:
    embeds = payload["embeds"]
    assert isinstance(embeds, list) and len(embeds) == 1
    embed = embeds[0]
    assert isinstance(embed, dict)
    return embed


def _make_record(
    *,
    name: str = "services.party.mutations",
    level: int = logging.ERROR,
    msg: str = "Something failed for server %s",
    args: tuple[object, ...] = ("111",),
    pathname: str = "/app/services/party/mutations.py",
    lineno: int = 42,
    exc: BaseException | None = None,
) -> logging.LogRecord:
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    return logging.LogRecord(
        name=name,
        level=level,
        pathname=pathname,
        lineno=lineno,
        msg=msg,
        args=args,
        exc_info=exc_info,
    )


def _raise_value_error() -> ValueError:
    try:
        raise ValueError("bad value")
    except ValueError as err:
        return err


def _raise_runtime_error() -> RuntimeError:
    try:
        raise RuntimeError("boom")
    except RuntimeError as err:
        return err


def _make_mock_session(*, status: int = 204, body: str = "", post_error: BaseException | None = None) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.text = AsyncMock(return_value=body)

    context_manager = MagicMock()
    if post_error is not None:
        context_manager.__aenter__ = AsyncMock(side_effect=post_error)
    else:
        context_manager.__aenter__ = AsyncMock(return_value=response)
    context_manager.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.post = MagicMock(return_value=context_manager)
    session.close = AsyncMock()
    return session


@pytest.mark.parametrize(
    "url",
    [
        VALID_WEBHOOK_URL,
        f"  {VALID_WEBHOOK_URL}  ",
        "https://discordapp.com/api/webhooks/123456789/token-value_1.2",
        "https://canary.discord.com/api/v10/webhooks/123456789/token123?thread_id=98765",
        "https://ptb.discord.com/api/webhooks/123456789/token123",
    ],
)
def test_alert_webhook_url_validation_accepts_valid_urls(url: str):
    assert is_configured_alert_webhook_url(url) is True
    assert require_alert_webhook_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://discord.com/api/webhooks/",
        "https://discord.com/api/webhooks/<webhook_id>/<webhook_token>",
        "http://discord.com/api/webhooks/123456789/token123",
        "https://example.com/api/webhooks/123456789/token123",
        "https://discord.com/api/webhooks/123456789/..",
        "https://discord.com/api/webhooks/123456789/.?wait=true",
        "https://discord.com/api/webhooks/notanumber/token123",
        "https://discord.com/api/webhooks/123456789/token with space",
    ],
)
def test_alert_webhook_url_validation_rejects_invalid_urls(url: str):
    assert is_configured_alert_webhook_url(url) is False
    with pytest.raises(ValueError, match="ALERT_WEBHOOK_URL is missing or invalid"):
        require_alert_webhook_url(url)


def test_alert_webhook_url_reads_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    assert is_configured_alert_webhook_url() is False

    monkeypatch.setenv("ALERT_WEBHOOK_URL", VALID_WEBHOOK_URL)
    assert is_configured_alert_webhook_url() is True
    assert require_alert_webhook_url() == VALID_WEBHOOK_URL


def test_should_alert_log_record_filters_levels_loggers_and_exceptions():
    # Level filtering
    for level in (logging.DEBUG, logging.INFO, logging.WARNING):
        assert should_alert_log_record(record=_make_record(level=level)) is False
    assert should_alert_log_record(record=_make_record(level=logging.ERROR)) is True
    assert should_alert_log_record(record=_make_record(level=logging.CRITICAL)) is True

    # Excluded / non-allowlisted loggers
    for excluded_name in (
        "utils.alerting",
        "discord.webhook",
        "discord.webhook.async_",
        "aiohttp",
        "aiohttp.client",
        "discord.gateway",
        "pymongo.topology",
        "db.timeouts",
        "asyncio",
    ):
        assert should_alert_log_record(record=_make_record(name=excluded_name)) is False

    # Allowlisted loggers
    for allowed_name in (
        "grouchibot",
        "bot",
        "cogs.party",
        "handlers.fame.slash",
        "services.common",
        "views.server_config.controls",
        "data.timeout.queries",
        "data.party.executors",
        "utils.avatars",
        "discord.client",
        "discord.app_commands.tree",
        "discord.ext.commands.bot",
        "discord.ui.view",
        "discord.ui.modal",
        "discord.ext.tasks",
    ):
        assert should_alert_log_record(record=_make_record(name=allowed_name)) is True

    # Transient discord.client reconnect is suppressed; event callback error is alerted
    reconnect_rec = _make_record(
        name="discord.client",
        msg="Attempting a reconnect in %.2fs",
        args=(5.0,),
        exc=OSError("reset"),
    )
    assert should_alert_log_record(record=reconnect_rec) is False
    event_rec = _make_record(
        name="discord.client",
        msg="Ignoring exception in %s",
        args=("on_ready",),
        exc=_raise_runtime_error(),
    )
    assert should_alert_log_record(record=event_rec) is True

    # Expected Discord user/check exceptions are filtered out
    dummy_cmd = MagicMock(spec=app_commands.Command)
    dummy_cmd.name = "party"
    for non_alertable in (
        app_commands.CheckFailure("denied"),
        app_commands.NoPrivateMessage("guild only"),
        app_commands.CommandOnCooldown(app_commands.Cooldown(1, 5.0), 3.0),
        app_commands.TransformerError("bad", discord.AppCommandOptionType.user, MagicMock()),
        app_commands.CommandNotFound("missing", parents=[]),
        commands.CheckFailure("denied"),
        commands.UserInputError("bad input"),
        commands.BadArgument("bad arg"),
        commands.CommandNotFound("missing"),
        commands.CommandOnCooldown(commands.Cooldown(1, 5.0), 3.0, commands.BucketType.user),
        commands.DisabledCommand("disabled"),
        commands.MaxConcurrencyReached(1, commands.BucketType.default),
    ):
        assert should_alert_log_record(record=_make_record(exc=non_alertable)) is False

    # CommandInvokeError & ConversionError are alertable
    assert (
        should_alert_log_record(
            record=_make_record(
                name="discord.app_commands.tree",
                exc=app_commands.CommandInvokeError(dummy_cmd, _raise_runtime_error()),
            )
        )
        is True
    )
    assert (
        should_alert_log_record(
            record=_make_record(
                name="discord.ext.commands.bot",
                exc=commands.CommandInvokeError(_raise_runtime_error()),
            )
        )
        is True
    )
    assert (
        should_alert_log_record(
            record=_make_record(
                name="discord.ext.commands.bot",
                exc=commands.ConversionError(MagicMock(), _raise_value_error()),
            )
        )
        is True
    )


def test_build_error_fingerprint_deduplicates_dynamic_args_and_distinguishes_root_causes():
    rec_server_a = _make_record(msg="Failed for server %s", args=("111",), exc=_raise_runtime_error())
    rec_server_b = _make_record(msg="Failed for server %s", args=("222",), exc=_raise_runtime_error())
    assert build_error_fingerprint(record=rec_server_a) == build_error_fingerprint(record=rec_server_b)

    dummy_cmd = MagicMock(spec=app_commands.Command)
    dummy_cmd.name = "party"
    tree_err_a = _make_record(
        name="discord.app_commands.tree",
        msg="Ignoring exception in command %r",
        args=("party",),
        lineno=100,
        exc=app_commands.CommandInvokeError(dummy_cmd, _raise_runtime_error()),
    )
    tree_err_a_repeat = _make_record(
        name="discord.app_commands.tree",
        msg="Ignoring exception in command %r",
        args=("fame",),
        lineno=100,
        exc=app_commands.CommandInvokeError(dummy_cmd, _raise_runtime_error()),
    )
    tree_err_b = _make_record(
        name="discord.app_commands.tree",
        msg="Ignoring exception in command %r",
        args=("fame",),
        lineno=100,
        exc=app_commands.CommandInvokeError(dummy_cmd, _raise_value_error()),
    )

    assert build_error_fingerprint(record=tree_err_a) == build_error_fingerprint(record=tree_err_a_repeat)
    assert build_error_fingerprint(record=tree_err_a) != build_error_fingerprint(record=tree_err_b)


@pytest.mark.parametrize(
    ("raw_text", "expected_redacted", "has_credentials"),
    [
        (
            "connect failed: postgres://appuser:s3cr3t@localhost:5432/grouchibot",
            "connect failed: postgres://[REDACTED]@localhost:5432/grouchibot",
            True,
        ),
        (
            "connect failed: postgresql://appuser:s3cr3t@ep-cool-rain-123456-pooler.us-east-2.aws.neon.tech"
            "/neondb?sslmode=require&channel_binding=require",
            "connect failed: postgresql://[REDACTED]@ep-cool-rain-123456-pooler.us-east-2.aws.neon.tech"
            "/neondb?sslmode=require&channel_binding=require",
            True,
        ),
        (
            "connect failed: postgresql+psycopg://appuser:s3cr3t@db.example.com:5432/grouchibot",
            "connect failed: postgresql+psycopg://[REDACTED]@db.example.com:5432/grouchibot",
            True,
        ),
        (
            "connect failed: postgresql+psycopg://appuser:s3cr3t@/grouchibot?host=/var/run/postgresql",
            "connect failed: postgresql+psycopg://[REDACTED]@/grouchibot?host=/var/run/postgresql",
            True,
        ),
        (
            "connect failed: postgresql:///grouchibot?host=/var/run/postgresql",
            "connect failed: postgresql:///grouchibot?host=/var/run/postgresql",
            False,
        ),
        (
            "connect failed: POSTGRES://appuser:s3cr3t@host/db",
            "connect failed: POSTGRES://[REDACTED]@host/db",
            True,
        ),
        (
            "connect failed: POSTGRESQL://appuser:s3cr3t@host/db",
            "connect failed: POSTGRESQL://[REDACTED]@host/db",
            True,
        ),
        (
            "connect failed: PostgreSQL+Psycopg://appuser:s3cr3t@host:5432/db?sslmode=require",
            "connect failed: PostgreSQL+Psycopg://[REDACTED]@host:5432/db?sslmode=require",
            True,
        ),
        (
            "connect failed: POSTGRESQL+PSYCOPG://appuser:s3cr3t@host:5432/db",
            "connect failed: POSTGRESQL+PSYCOPG://[REDACTED]@host:5432/db",
            True,
        ),
    ],
)
def test_redact_sensitive_text_redacts_postgres_urls(
    raw_text: str,
    expected_redacted: str,
    has_credentials: bool,
):
    redacted = redact_sensitive_text(text=raw_text)
    assert redacted == expected_redacted
    if has_credentials:
        assert "appuser" not in redacted
        assert "s3cr3t" not in redacted


def test_redact_sensitive_text_and_build_alert_embed_payload():
    raw = (
        f"Failed posting to {VALID_WEBHOOK_URL} with "
        "postgresql://admin:supersecret@cluster0.example.com/grouchibot "
        "token=my-secret-bot-token"
    )
    redacted = redact_sensitive_text(text=raw, extra_secrets=("my-secret-bot-token",))
    assert VALID_WEBHOOK_URL not in redacted
    assert "supersecret" not in redacted
    assert "my-secret-bot-token" not in redacted
    assert "[REDACTED_WEBHOOK_URL]" in redacted
    assert "postgresql://[REDACTED]@cluster0.example.com/grouchibot" in redacted
    assert "[REDACTED]" in redacted

    # Long traceback with triple backticks gets escaped and tail-truncated under Discord's limit
    try:
        raise RuntimeError("boom ```breakout```")
    except RuntimeError as err:
        exc = err

    record = _make_record(
        level=logging.CRITICAL,
        msg="Fatal failure with secret %s",
        args=("secret-token-value",),
        exc=exc,
    )
    event = build_alert_event(record=record, extra_secrets=("secret-token-value",))
    assert event.traceback_text is not None
    event = replace(
        event,
        traceback_text=('  File "/app/frame.py", line 10, in step\n' * 120) + event.traceback_text,
    )
    payload = build_alert_embed_payload(event=event, suppressed_count=4, hostname="vm-host")

    assert payload["username"] == WEBHOOK_USERNAME
    assert payload["allowed_mentions"] == {"parse": []}
    embed = _first_embed(payload)
    assert embed["title"] == "Runtime Error: RuntimeError"
    assert embed["color"] == EMBED_COLOR_CRITICAL
    assert embed["footer"] == {"text": "Host: vm-host | Level: CRITICAL"}
    assert len(embed["description"]) <= 3800
    assert "... (truncated)\n" in embed["description"]
    assert "secret-token-value" not in embed["description"]
    assert "RuntimeError:" in embed["description"]
    assert "```breakout" not in embed["description"]

    field_map = {field["name"]: field["value"] for field in embed["fields"]}
    assert field_map["Logger"] == "`services.party.mutations`"
    assert field_map["Exception"] == "`RuntimeError`"
    assert "4 repeat(s)" in field_map["Suppressed"]

    # Non-exception ERROR log uses ERROR color and omits Exception/Suppressed fields
    plain_event = build_alert_event(record=_make_record(level=logging.ERROR, msg="Plain error", args=(), exc=None))
    plain_payload = build_alert_embed_payload(event=plain_event, suppressed_count=0, hostname="vm-host")
    plain_embed = _first_embed(plain_payload)
    assert plain_embed["title"] == "Runtime Error (ERROR)"
    assert plain_embed["color"] == EMBED_COLOR_ERROR
    assert plain_embed["description"] == "Plain error"
    assert [f["name"] for f in plain_embed["fields"]] == ["Logger", "Location"]


async def test_handler_delivers_deduplicates_and_caps_bursts():
    curr_time = [100.0]
    session = _make_mock_session(status=204)
    handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=300.0,
        burst_window_seconds=60.0,
        max_alerts_per_window=2,
        clock=lambda: curr_time[0],
        hostname="test-vm",
        session=session,
    )
    test_logger = logging.getLogger("services.test_alerting_delivery")
    test_logger.setLevel(logging.DEBUG)
    test_logger.propagate = False

    def log_guild_failure(guild_id: str) -> None:
        test_logger.error("Failure for guild %s", guild_id, exc_info=_raise_runtime_error())

    def log_third_failure() -> None:
        test_logger.error("Third distinct failure")

    handler.start(root_logger=test_logger)
    try:
        # 1. First alert delivers
        log_guild_failure("111")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert session.post.call_count == 1
        call_kwargs = session.post.call_args.kwargs
        assert session.post.call_args.args == (VALID_WEBHOOK_URL,)
        assert call_kwargs["headers"] == {"User-Agent": WEBHOOK_USER_AGENT}
        assert "Suppressed" not in {f["name"] for f in call_kwargs["json"]["embeds"][0]["fields"]}

        # 2. Repeat within cooldown is suppressed (different dynamic arg, same template & call site)
        curr_time[0] = 150.0
        log_guild_failure("222")
        await asyncio.sleep(0)
        assert session.post.call_count == 1

        # 3. Distinct errors hit global burst cap (max 2 per 60s window: t=100, t=155 -> 3rd at t=156 dropped)
        curr_time[0] = 155.0
        test_logger.error("Second distinct failure")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert session.post.call_count == 2

        curr_time[0] = 156.0
        log_third_failure()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert session.post.call_count == 2

        # 4. Once burst window slides, the 3rd error is NOT wrongly marked alerted and delivers immediately
        curr_time[0] = 220.0
        log_third_failure()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert session.post.call_count == 3

        # 5. Once error #1 cooldown expires, it delivers again and reports suppressed count
        curr_time[0] = 405.0
        log_guild_failure("333")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert session.post.call_count == 4
        fields = {f["name"]: f["value"] for f in session.post.call_args.kwargs["json"]["embeds"][0]["fields"]}
        assert "1 repeat(s) suppressed" in fields["Suppressed"]
    finally:
        await handler.aclose()


async def test_handler_handles_delivery_errors_cross_thread_emit_and_aclose(caplog: pytest.LogCaptureFixture):
    # HTTP 500 and ClientError are logged to internal logger without killing worker
    failing_session = _make_mock_session(status=500, body="internal server error")
    handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=0.0,
        max_alerts_per_window=10,
        session=failing_session,
    )
    test_logger = logging.getLogger("services.test_alerting_errors")
    test_logger.setLevel(logging.DEBUG)
    test_logger.propagate = False

    handler.start(root_logger=test_logger)
    try:
        with caplog.at_level(logging.WARNING, logger="utils.alerting"):
            test_logger.error("First error hitting 500")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert failing_session.post.call_count == 1
            assert "returned HTTP 500" in caplog.text

            failing_session.post.return_value.__aenter__ = AsyncMock(side_effect=aiohttp.ClientError("network down"))
            await asyncio.to_thread(test_logger.error, "Cross-thread error hitting ClientError")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert failing_session.post.call_count == 2
            assert "network down" in caplog.text
    finally:
        await handler.aclose()
        assert handler not in test_logger.handlers
        # External session is not closed by handler
        failing_session.close.assert_not_awaited()

    # Handler owning its own ClientSession closes it on aclose() and is idempotent
    owned_handler = DiscordErrorAlertHandler(webhook_url=VALID_WEBHOOK_URL)
    owned_logger = logging.getLogger("services.test_alerting_owned")
    owned_logger.propagate = False
    owned_handler.start(root_logger=owned_logger)
    assert owned_handler._session is not None
    assert owned_handler in owned_logger.handlers
    await owned_handler.aclose()
    assert owned_handler not in owned_logger.handlers
    assert owned_handler._session.closed is True
    await owned_handler.aclose()


async def test_worker_redacts_webhook_url_on_delivery_failures_and_continues(caplog: pytest.LogCaptureFixture):
    webhook_token = VALID_WEBHOOK_URL.rsplit("/", 1)[1]
    webhook_yarl_url = URL(VALID_WEBHOOK_URL)
    request_info = aiohttp.RequestInfo(
        url=webhook_yarl_url,
        method="POST",
        headers=CIMultiDictProxy(CIMultiDict()),
        real_url=webhook_yarl_url,
    )
    client_response_err = aiohttp.ClientResponseError(
        request_info,
        (),
        status=500,
        message="Internal Server Error",
    )

    session = _make_mock_session(status=500, body=f"rejected webhook {VALID_WEBHOOK_URL}")
    handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=0.0,
        max_alerts_per_window=10,
        session=session,
    )
    test_logger = logging.getLogger("services.test_alerting_redaction")
    test_logger.setLevel(logging.DEBUG)
    test_logger.propagate = False

    handler.start(root_logger=test_logger)
    try:
        with caplog.at_level(logging.WARNING, logger="utils.alerting"):
            # 1. HTTP 500 body containing the webhook URL is redacted
            test_logger.error("Trigger HTTP 500 body leak check")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert "returned HTTP 500" in caplog.text
            assert "[REDACTED_WEBHOOK_URL]" in caplog.text
            assert VALID_WEBHOOK_URL not in caplog.text
            assert webhook_token not in caplog.text

            caplog.clear()

            # 2. ClientResponseError embeds real_url in str(err) and must be redacted
            session.post.return_value.__aenter__ = AsyncMock(side_effect=client_response_err)
            test_logger.error("Trigger ClientResponseError leak check")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert "ClientResponseError" in caplog.text
            assert "[REDACTED_WEBHOOK_URL]" in caplog.text
            assert VALID_WEBHOOK_URL not in caplog.text
            assert webhook_token not in caplog.text

            caplog.clear()

            # 3. Unexpected Exception logs sanitized ERROR traceback and keeps worker alive
            session.post.return_value.__aenter__ = AsyncMock(
                side_effect=RuntimeError(f"unexpected failure for {VALID_WEBHOOK_URL}")
            )
            test_logger.error("Trigger unexpected Exception leak check")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert any(
                rec.levelno == logging.ERROR
                and "Unexpected error delivering Discord error alert webhook" in rec.message
                for rec in caplog.records
            )
            assert "[REDACTED_WEBHOOK_URL]" in caplog.text
            assert VALID_WEBHOOK_URL not in caplog.text
            assert webhook_token not in caplog.text

            # 4. Subsequent alert still delivers cleanly
            ok_response = MagicMock()
            ok_response.status = 204
            ok_response.text = AsyncMock(return_value="")
            session.post.return_value.__aenter__ = AsyncMock(return_value=ok_response)
            test_logger.error("Subsequent healthy delivery")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert session.post.call_count == 4
    finally:
        await handler.aclose()


def test_embed_payload_escaping_length_limits_and_total_budget():
    # 1. Escapes 3+ and 5+ backtick fences in both message and traceback
    event = build_alert_event(
        record=_make_record(
            msg="bad ```fence``` and `````five````` and ``````six``````",
            args=(),
            exc=None,
        )
    )
    event = replace(
        event,
        exc_type="RuntimeError",
        traceback_text="Traceback:\n  raise RuntimeError('`````five````` and ``````six``````')",
    )
    payload = build_alert_embed_payload(event=event, hostname="vm-host")
    desc = _first_embed(payload)["description"]
    assert isinstance(desc, str)
    # Only the single opening ```py\n and closing \n``` code fence may remain
    assert desc.count("```") == 2
    assert desc.endswith("\n```")
    assert "```py\n" in desc

    # 2. Traceback-less messages are allowed up to 3800 chars (not cut to 800)
    medium_event = build_alert_event(record=_make_record(msg="x" * 2000, args=(), exc=None))
    medium_payload = build_alert_embed_payload(event=medium_event, hostname="vm-host")
    assert _first_embed(medium_payload)["description"] == "x" * 2000

    long_event = build_alert_event(record=_make_record(msg="y" * 5000, args=(), exc=None))
    long_payload = build_alert_embed_payload(event=long_event, hostname="vm-host")
    long_desc = _first_embed(long_payload)["description"]
    assert len(long_desc) == 3800
    assert long_desc.endswith("...")

    # 3. Oversized metadata + description + fields + footer always stay within Discord's 6000-char embed budget
    oversized_event = replace(
        event,
        logger_name=("services.`" * 80),
        location=("very/long/path/`file.py:" + "1" * 300),
        exc_type=("VeryLong`Error" * 40),
        message="m" * 2000,
        traceback_text=("  File '/app/a.py', line 1\n" * 300),
    )
    oversized_payload = build_alert_embed_payload(
        event=oversized_event,
        suppressed_count=99,
        hostname="host-" * 100,
    )
    embed = _first_embed(oversized_payload)
    assert len(embed["title"]) <= 256
    assert len(embed["description"]) <= 3800
    assert len(embed["footer"]["text"]) <= 256
    for field in embed["fields"]:
        assert len(field["value"]) <= 256
        if field["name"] in {"Logger", "Location", "Exception"}:
            assert field["value"].startswith("`")
            assert field["value"].endswith("`")
            assert field["value"].count("`") == 2

    total_chars = (
        len(embed["title"])
        + len(embed["description"])
        + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"])
        + len(embed["footer"]["text"])
    )
    assert total_chars <= 6000


class _FakeResponseContext:
    def __init__(self, on_enter) -> None:
        self._on_enter = on_enter

    async def __aenter__(self):
        return await self._on_enter()

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


async def test_aclose_drains_times_out_and_propagates_caller_cancellation(monkeypatch: pytest.MonkeyPatch):
    # 1. Drains all queued alerts when posts complete before drain_timeout
    delivered: list[str] = []

    def make_fast_post(*, delay: float = 0.0):
        def fake_post(self_session, url, **kwargs):
            async def on_enter():
                await asyncio.sleep(delay)
                delivered.append(kwargs["json"]["embeds"][0]["description"])
                resp = MagicMock()
                resp.status = 204
                resp.text = AsyncMock(return_value="")
                return resp

            return _FakeResponseContext(on_enter)

        return fake_post

    monkeypatch.setattr(aiohttp.ClientSession, "post", make_fast_post())
    drain_handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=0.0,
        max_alerts_per_window=10,
    )
    drain_logger = logging.getLogger("services.test_alerting_drain")
    drain_logger.setLevel(logging.DEBUG)
    drain_logger.propagate = False
    drain_handler.start(root_logger=drain_logger)
    drain_logger.error("Queued alert one")
    drain_logger.error("Queued alert two")
    await drain_handler.aclose(drain_timeout=1.0)
    assert delivered == ["Queued alert one", "Queued alert two"]
    assert drain_handler not in drain_logger.handlers
    assert drain_handler._session is not None and drain_handler._session.closed is True

    # 2. Cancels hanging worker on drain_timeout and still closes owned session
    worker_started = asyncio.Event()
    worker_cancelled = False

    def hanging_post(self_session, url, **kwargs):
        async def on_enter():
            nonlocal worker_cancelled
            worker_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                worker_cancelled = True
                raise

        return _FakeResponseContext(on_enter)

    monkeypatch.setattr(aiohttp.ClientSession, "post", hanging_post)
    timeout_handler = DiscordErrorAlertHandler(webhook_url=VALID_WEBHOOK_URL)
    timeout_logger = logging.getLogger("services.test_alerting_timeout")
    timeout_logger.setLevel(logging.DEBUG)
    timeout_logger.propagate = False
    timeout_handler.start(root_logger=timeout_logger)
    timeout_logger.error("Hanging alert")
    await asyncio.wait_for(worker_started.wait(), timeout=2.0)
    await timeout_handler.aclose(drain_timeout=0.02)
    assert worker_cancelled is True
    assert timeout_handler not in timeout_logger.handlers
    assert timeout_handler._session is not None and timeout_handler._session.closed is True

    # 3. External cancellation of caller awaiting aclose() propagates CancelledError and closes session
    worker_started = asyncio.Event()
    worker_cancelled = False
    cancel_handler = DiscordErrorAlertHandler(webhook_url=VALID_WEBHOOK_URL)
    cancel_logger = logging.getLogger("services.test_alerting_cancel")
    cancel_logger.setLevel(logging.DEBUG)
    cancel_logger.propagate = False
    cancel_handler.start(root_logger=cancel_logger)
    cancel_logger.error("Hanging alert for external cancel")
    await asyncio.wait_for(worker_started.wait(), timeout=2.0)

    close_task = asyncio.create_task(cancel_handler.aclose(drain_timeout=5.0))
    await asyncio.sleep(0)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert worker_cancelled is True
    assert cancel_handler not in cancel_logger.handlers
    assert cancel_handler._session is not None and cancel_handler._session.closed is True


async def test_handler_lru_eviction_and_queue_full_suppression():
    # 1. LRU eviction when max_tracked_fingerprints is exceeded
    curr_time = [10.0]
    lru_session = _make_mock_session(status=204)
    lru_handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=300.0,
        max_alerts_per_window=10,
        max_tracked_fingerprints=2,
        clock=lambda: curr_time[0],
        session=lru_session,
    )
    lru_logger = logging.getLogger("services.test_alerting_lru")
    lru_logger.setLevel(logging.DEBUG)
    lru_logger.propagate = False

    def log_a() -> None:
        lru_logger.error("Error A")

    def log_b() -> None:
        lru_logger.error("Error B")

    def log_c() -> None:
        lru_logger.error("Error C")

    lru_handler.start(root_logger=lru_logger)
    try:
        log_a()
        log_b()
        log_c()  # Evicts A from OrderedDict
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert lru_session.post.call_count == 3

        # B is still tracked and suppressed within cooldown
        curr_time[0] = 20.0
        log_b()
        await asyncio.sleep(0)
        assert lru_session.post.call_count == 3

        # A was evicted, so logging A again within cooldown alerts immediately
        log_a()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert lru_session.post.call_count == 4
    finally:
        await lru_handler.aclose()

    # 2. QueueFull increments suppressed_count for existing fingerprints, without putting new ones in cooldown
    q_now = [0.0]
    started = asyncio.Event()
    release = asyncio.Event()
    call_idx = 0

    def blocked_first_post(url, **kwargs):
        nonlocal call_idx
        call_idx += 1
        current_call = call_idx

        async def on_enter():
            if current_call == 1:
                started.set()
                await release.wait()
            resp = MagicMock()
            resp.status = 204
            resp.text = AsyncMock(return_value="")
            return resp

        return _FakeResponseContext(on_enter)

    q_session = MagicMock(spec=aiohttp.ClientSession)
    q_session.closed = False
    q_session.post = MagicMock(side_effect=blocked_first_post)
    q_session.close = AsyncMock()

    q_handler = DiscordErrorAlertHandler(
        webhook_url=VALID_WEBHOOK_URL,
        cooldown_seconds=10.0,
        max_alerts_per_window=20,
        queue_maxsize=1,
        clock=lambda: q_now[0],
        session=q_session,
    )
    q_logger = logging.getLogger("services.test_alerting_qfull")
    q_logger.setLevel(logging.DEBUG)
    q_logger.propagate = False

    def q_log_a() -> None:
        q_logger.error("Queue error A")

    def q_log_b() -> None:
        q_logger.error("Queue error B")

    def q_log_c() -> None:
        q_logger.error("Queue error C")

    q_handler.start(root_logger=q_logger)
    try:
        # Worker pops A and blocks on release; queue becomes empty
        q_log_a()
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Enqueue B so queue (maxsize=1) is now full
        q_now[0] = 1.0
        q_log_b()

        # Past A's cooldown (10s), A hits QueueFull -> increments A's suppressed_count
        # Brand-new C hits QueueFull -> dropped without entering cooldown
        q_now[0] = 15.0
        q_log_a()
        q_log_c()

        # Unblock worker and drain A & B
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert q_session.post.call_count == 2

        # C was never marked alerted, so it delivers immediately
        q_now[0] = 16.0
        q_log_c()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert q_session.post.call_count == 3

        # Next A alert reports the 1 QueueFull suppression
        q_now[0] = 20.0
        q_log_a()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert q_session.post.call_count == 4
        fields = {f["name"]: f["value"] for f in q_session.post.call_args.kwargs["json"]["embeds"][0]["fields"]}
        assert fields["Suppressed"] == "1 repeat(s) suppressed since last alert"
    finally:
        release.set()
        await q_handler.aclose()


def test_handler_extra_secrets_redacts_classicrank_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLASSICRANK_API_KEY", "cr_live_super_secret_key_123")
    handler = DiscordErrorAlertHandler(webhook_url=VALID_WEBHOOK_URL)

    record = _make_record(
        msg="ClassicRank failed with key %s",
        args=("cr_live_super_secret_key_123",),
        exc=RuntimeError("Bearer cr_live_super_secret_key_123 rejected"),
    )
    event = build_alert_event(record=record, extra_secrets=handler._extra_secrets())

    assert "cr_live_super_secret_key_123" not in event.message
    assert "[REDACTED]" in event.message
    assert event.traceback_text is not None
    assert "cr_live_super_secret_key_123" not in event.traceback_text
    assert "[REDACTED]" in event.traceback_text
