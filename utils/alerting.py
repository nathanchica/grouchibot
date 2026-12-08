import asyncio
import logging
import os
import re
import socket
import time
import traceback
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Final

import aiohttp
from discord import app_commands
from discord.ext import commands

_internal_logger = logging.getLogger(__name__)

ALERT_WEBHOOK_ENV_VAR: Final[str] = "ALERT_WEBHOOK_URL"
DISCORD_WEBHOOK_URL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9._-]+(?:\?[^\s]+)?$"
)
_DOT_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"/webhooks/[0-9]+/\.\.?(?:\?|$)")

DEFAULT_ERROR_COOLDOWN_SECONDS: Final[float] = 300.0
DEFAULT_BURST_WINDOW_SECONDS: Final[float] = 60.0
DEFAULT_MAX_ALERTS_PER_WINDOW: Final[int] = 5
DEFAULT_MAX_TRACKED_FINGERPRINTS: Final[int] = 512
DEFAULT_QUEUE_MAXSIZE: Final[int] = 32
DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 10.0
DEFAULT_CLOSE_DRAIN_TIMEOUT_SECONDS: Final[float] = 3.0

EMBED_COLOR_ERROR: Final[int] = 15158332
EMBED_COLOR_CRITICAL: Final[int] = 10038562
WEBHOOK_USERNAME: Final[str] = "Grouchibot Error Alert"
WEBHOOK_USER_AGENT: Final[str] = "grouchibot-error-alert/1.0"

_MAX_DESCRIPTION_LENGTH: Final[int] = 3800
_MAX_MESSAGE_PREVIEW_LENGTH: Final[int] = 800
_MAX_FIELD_VALUE_LENGTH: Final[int] = 256
_MAX_TITLE_LENGTH: Final[int] = 256
_MAX_FOOTER_LENGTH: Final[int] = 256
_MAX_UNWRAP_DEPTH: Final[int] = 5

_CODE_FENCE_PATTERN: Final[re.Pattern[str]] = re.compile(r"`{3,}")

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent

_EXCLUDED_LOGGER_PREFIXES: Final[tuple[str, ...]] = (__name__, "discord.webhook", "aiohttp")
_ALLOWED_LOGGER_PREFIXES: Final[tuple[str, ...]] = (
    "grouchibot",
    "bot",
    "cogs",
    "handlers",
    "services",
    "views",
    "db",
    "data",
    "utils",
    "discord.client",
    "discord.app_commands.tree",
    "discord.ext.commands.bot",
    "discord.ui.view",
    "discord.ui.modal",
    "discord.ext.tasks",
)

NON_ALERTABLE_DISCORD_EXCEPTIONS: Final[tuple[type[BaseException], ...]] = (
    app_commands.CheckFailure,
    app_commands.TransformerError,
    app_commands.CommandNotFound,
    commands.CheckFailure,
    commands.UserInputError,
    commands.CommandNotFound,
    commands.CommandOnCooldown,
    commands.DisabledCommand,
    commands.MaxConcurrencyReached,
)

_WEBHOOK_SECRET_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9._-]+(?:\?[^\s\"']+)?"
)
_MONGO_CREDENTIAL_PATTERN: Final[re.Pattern[str]] = re.compile(r"(mongodb(?:\+srv)?://)[^@\s/]+@")
_POSTGRES_CREDENTIAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(postgres(?:ql)?(?:\+[a-z0-9_]+)?://)[^@\s/]+@",
    re.IGNORECASE,
)

type ErrorFingerprint = tuple[str, str, int, str, str | None, str | None, int | None]


@dataclass(frozen=True, slots=True)
class ErrorAlertEvent:
    """Structured error log event prepared for Discord webhook delivery."""

    fingerprint: ErrorFingerprint
    levelno: int
    levelname: str
    logger_name: str
    location: str
    message: str
    exc_type: str | None
    traceback_text: str | None
    created_at: datetime


@dataclass(slots=True)
class _FingerprintState:
    last_alerted_at: float
    suppressed_count: int = 0


def get_alert_webhook_url(url: str | None = None) -> str:
    """Returns the stripped Discord alert webhook URL from `url` or `ALERT_WEBHOOK_URL`."""
    raw = url if url is not None else os.getenv(ALERT_WEBHOOK_ENV_VAR)
    return (raw or "").strip()


def is_configured_alert_webhook_url(url: str | None = None) -> bool:
    """Returns True when `url` (or `ALERT_WEBHOOK_URL`) is a valid Discord webhook URL."""
    candidate = get_alert_webhook_url(url)
    if not candidate:
        return False
    if not DISCORD_WEBHOOK_URL_PATTERN.fullmatch(candidate):
        return False
    return _DOT_TOKEN_PATTERN.search(candidate) is None


def require_alert_webhook_url(url: str | None = None) -> str:
    """Returns the validated Discord webhook URL or raises ValueError if missing/invalid."""
    candidate = get_alert_webhook_url(url)
    if not is_configured_alert_webhook_url(candidate):
        raise ValueError(
            "ALERT_WEBHOOK_URL is missing or invalid in .env! "
            "Please add a valid Discord webhook URL to .env before starting the bot."
        )
    return candidate


def _matches_logger_prefix(*, logger_name: str, prefixes: tuple[str, ...]) -> bool:
    return any(logger_name == prefix or logger_name.startswith(f"{prefix}.") for prefix in prefixes)


def _extract_exception_info(*, record: logging.LogRecord) -> tuple[BaseException, TracebackType | None] | None:
    exc_info = record.exc_info
    if isinstance(exc_info, tuple) and len(exc_info) >= 2 and isinstance(exc_info[1], BaseException):
        tb = exc_info[2] if len(exc_info) >= 3 else None
        return exc_info[1], tb
    return None


def should_alert_log_record(*, record: logging.LogRecord) -> bool:
    """Returns True if `record` is an actionable runtime error that should trigger a Discord alert."""
    if record.levelno < logging.ERROR:
        return False
    if _matches_logger_prefix(logger_name=record.name, prefixes=_EXCLUDED_LOGGER_PREFIXES):
        return False
    if not _matches_logger_prefix(logger_name=record.name, prefixes=_ALLOWED_LOGGER_PREFIXES):
        return False
    if (
        record.name == "discord.client"
        and isinstance(record.msg, str)
        and record.msg.startswith("Attempting a reconnect in ")
    ):
        return False
    extracted = _extract_exception_info(record=record)
    return extracted is None or not isinstance(extracted[0], NON_ALERTABLE_DISCORD_EXCEPTIONS)


def _unwrap_exception(exc: BaseException) -> BaseException:
    current = exc
    for _ in range(_MAX_UNWRAP_DEPTH):
        original = getattr(current, "original", None)
        if not isinstance(original, BaseException) or original is current:
            break
        current = original
    return current


def build_error_fingerprint(*, record: logging.LogRecord) -> ErrorFingerprint:
    """Builds a stable deduplication key from log site, message template, and root exception."""
    msg_template = str(record.msg)
    exc_type: str | None = None
    tb_file: str | None = None
    tb_line: int | None = None

    extracted = _extract_exception_info(record=record)
    if extracted is not None:
        exc, record_tb = extracted
        root_exc = _unwrap_exception(exc)
        exc_type = f"{type(root_exc).__module__}.{type(root_exc).__qualname__}"
        tb = root_exc.__traceback__ or record_tb
        if tb is not None:
            frames = traceback.extract_tb(tb)
            if frames:
                last_frame = frames[-1]
                tb_file = last_frame.filename
                tb_line = last_frame.lineno

    return (
        record.name,
        record.pathname,
        record.lineno,
        msg_template,
        exc_type,
        tb_file,
        tb_line,
    )


def redact_sensitive_text(*, text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redacts webhook URLs, database credentials, and explicit runtime secret values from `text`."""
    sanitized = _WEBHOOK_SECRET_PATTERN.sub("[REDACTED_WEBHOOK_URL]", text)
    sanitized = _MONGO_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]@", sanitized)
    sanitized = _POSTGRES_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]@", sanitized)
    for secret in extra_secrets:
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def _escape_code_block(text: str) -> str:
    return _CODE_FENCE_PATTERN.sub(lambda match: "\u200b".join(match.group(0)), text)


def _format_inline_code_field(value: str) -> str:
    sanitized = value.replace("`", "'")
    inner_limit = _MAX_FIELD_VALUE_LENGTH - 2
    if len(sanitized) > inner_limit:
        sanitized = f"{sanitized[: inner_limit - 3]}..."
    return f"`{sanitized}`"


def _truncate_tail(*, text: str, max_length: int) -> str:
    if max_length <= 0:
        return ""
    if len(text) <= max_length:
        return text
    marker = "... (truncated)\n"
    if max_length <= len(marker):
        return text[-max_length:]
    tail = text[-(max_length - len(marker)) :]
    if "\n" in tail:
        trimmed = tail.split("\n", 1)[1]
        if trimmed:
            tail = trimmed
    return f"{marker}{tail}"


def _format_location(*, pathname: str, lineno: int) -> str:
    if not pathname:
        return f"unknown:{lineno}"
    try:
        display_path = Path(pathname).resolve().relative_to(_REPO_ROOT).as_posix()
    except (OSError, ValueError):
        display_path = Path(pathname).name or pathname
    return f"{display_path}:{lineno}"


def build_alert_event(
    *,
    record: logging.LogRecord,
    extra_secrets: Sequence[str] = (),
) -> ErrorAlertEvent:
    """Converts a `logging.LogRecord` into a sanitized `ErrorAlertEvent`."""
    try:
        raw_message = record.getMessage()
    except Exception:
        raw_message = str(record.msg)

    sanitized_message = redact_sensitive_text(text=raw_message, extra_secrets=extra_secrets)

    exc_type_name: str | None = None
    traceback_text: str | None = None
    extracted = _extract_exception_info(record=record)
    if extracted is not None:
        exc, record_tb = extracted
        root_exc = _unwrap_exception(exc)
        exc_type_name = type(root_exc).__qualname__
        tb = exc.__traceback__ or record_tb
        formatted_tb = "".join(traceback.format_exception(type(exc), exc, tb)).strip()
        if formatted_tb:
            traceback_text = redact_sensitive_text(text=formatted_tb, extra_secrets=extra_secrets)

    return ErrorAlertEvent(
        fingerprint=build_error_fingerprint(record=record),
        levelno=record.levelno,
        levelname=record.levelname,
        logger_name=record.name,
        location=_format_location(pathname=record.pathname, lineno=record.lineno),
        message=sanitized_message,
        exc_type=exc_type_name,
        traceback_text=traceback_text,
        created_at=datetime.fromtimestamp(record.created, tz=UTC),
    )


def build_alert_embed_payload(
    *,
    event: ErrorAlertEvent,
    suppressed_count: int = 0,
    hostname: str | None = None,
) -> dict[str, object]:
    """Builds a Discord webhook JSON payload describing `event`."""
    title = (f"Runtime Error: {event.exc_type}" if event.exc_type else f"Runtime Error ({event.levelname})")[
        :_MAX_TITLE_LENGTH
    ]
    color = EMBED_COLOR_CRITICAL if event.levelno >= logging.CRITICAL else EMBED_COLOR_ERROR

    fields: list[dict[str, object]] = [
        {"name": "Logger", "value": _format_inline_code_field(event.logger_name), "inline": True},
        {"name": "Location", "value": _format_inline_code_field(event.location), "inline": True},
    ]
    if event.exc_type:
        fields.append({"name": "Exception", "value": _format_inline_code_field(event.exc_type), "inline": True})
    if suppressed_count > 0:
        fields.append(
            {
                "name": "Suppressed",
                "value": f"{suppressed_count} repeat(s) suppressed since last alert"[:_MAX_FIELD_VALUE_LENGTH],
                "inline": False,
            }
        )

    escaped_message = _escape_code_block(event.message.strip())
    if event.traceback_text:
        if len(escaped_message) > _MAX_MESSAGE_PREVIEW_LENGTH:
            msg_preview = f"{escaped_message[: _MAX_MESSAGE_PREVIEW_LENGTH - 3]}..."
        else:
            msg_preview = escaped_message
        escaped_tb = _escape_code_block(event.traceback_text)
        prefix = f"{msg_preview}\n\n```py\n" if msg_preview else "```py\n"
        suffix = "\n```"
        tb_budget = _MAX_DESCRIPTION_LENGTH - len(prefix) - len(suffix)
        truncated_tb = _truncate_tail(text=escaped_tb, max_length=tb_budget)
        description = f"{prefix}{truncated_tb}{suffix}"
    else:
        if len(escaped_message) > _MAX_DESCRIPTION_LENGTH:
            description = f"{escaped_message[: _MAX_DESCRIPTION_LENGTH - 3]}..."
        else:
            description = escaped_message or "(no log message)"

    resolved_hostname = hostname or socket.gethostname() or "unknown"
    footer_text = f"Host: {resolved_hostname} | Level: {event.levelname}"[:_MAX_FOOTER_LENGTH]

    return {
        "username": WEBHOOK_USERNAME,
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": title,
                "description": description,
                "color": color,
                "fields": fields,
                "footer": {"text": footer_text},
                "timestamp": event.created_at.isoformat(),
            }
        ],
    }


class DiscordErrorAlertHandler(logging.Handler):
    """Non-blocking asyncio logging handler that posts deduplicated ERROR+ alerts to a Discord webhook."""

    def __init__(
        self,
        *,
        webhook_url: str,
        cooldown_seconds: float = DEFAULT_ERROR_COOLDOWN_SECONDS,
        burst_window_seconds: float = DEFAULT_BURST_WINDOW_SECONDS,
        max_alerts_per_window: int = DEFAULT_MAX_ALERTS_PER_WINDOW,
        max_tracked_fingerprints: int = DEFAULT_MAX_TRACKED_FINGERPRINTS,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        hostname: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__(level=logging.ERROR)
        self._webhook_url = require_alert_webhook_url(webhook_url)
        self._cooldown_seconds = cooldown_seconds
        self._burst_window_seconds = burst_window_seconds
        self._max_alerts_per_window = max_alerts_per_window
        self._max_tracked_fingerprints = max_tracked_fingerprints
        self._queue_maxsize = queue_maxsize
        self._http_timeout_seconds = http_timeout_seconds
        self._clock = clock
        self._hostname = hostname

        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[tuple[ErrorAlertEvent, int] | None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None
        self._attached_logger: logging.Logger | None = None
        self._closed: bool = False
        self._fingerprints: OrderedDict[ErrorFingerprint, _FingerprintState] = OrderedDict()
        self._recent_alert_timestamps: deque[float] = deque()

    def _extra_secrets(self) -> tuple[str, ...]:
        secrets = [self._webhook_url]
        for env_name in ("DISCORD_TOKEN", "MONGODB_URI", "DATABASE_URL", "DIRECT_DATABASE_URL", ALERT_WEBHOOK_ENV_VAR):
            val = os.getenv(env_name, "").strip()
            if val:
                secrets.append(val)
        return tuple(dict.fromkeys(secrets))

    def start(self, *, root_logger: logging.Logger | None = None) -> None:
        """Starts the async webhook worker on the running event loop and attaches the handler."""
        if self._closed:
            raise RuntimeError("Cannot start a closed DiscordErrorAlertHandler.")
        if self._worker_task is not None and not self._worker_task.done():
            return

        loop = asyncio.get_running_loop()
        self._loop = loop
        queue: asyncio.Queue[tuple[ErrorAlertEvent, int] | None] = asyncio.Queue(maxsize=self._queue_maxsize)
        self._queue = queue
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._http_timeout_seconds),
            )
        session = self._session
        self._worker_task = loop.create_task(
            self._worker(queue=queue, session=session),
            name="grouchibot-error-alerter",
        )

        target_logger = root_logger if root_logger is not None else logging.getLogger()
        if self not in target_logger.handlers:
            target_logger.addHandler(self)
        self._attached_logger = target_logger

    def emit(self, record: logging.LogRecord) -> None:
        """Filters, formats, and schedules an alert event onto the running event loop."""
        loop = self._loop
        if self._closed or loop is None or loop.is_closed():
            return
        try:
            if not should_alert_log_record(record=record):
                return
            event = build_alert_event(record=record, extra_secrets=self._extra_secrets())
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is loop:
                self._enqueue_event(event)
            else:
                try:
                    loop.call_soon_threadsafe(self._enqueue_event, event)
                except RuntimeError:
                    return
        except Exception as err:
            if _internal_logger.isEnabledFor(logging.DEBUG):
                formatted_tb = "".join(traceback.format_exception(type(err), err, err.__traceback__)).strip()
                sanitized_tb = redact_sensitive_text(
                    text=formatted_tb,
                    extra_secrets=self._extra_secrets(),
                )
                _internal_logger.debug("Ignored failure while processing log record for alerting:\n%s", sanitized_tb)

    def _enqueue_event(self, event: ErrorAlertEvent) -> None:
        if self._closed or self._queue is None:
            return

        now = self._clock()
        state = self._fingerprints.get(event.fingerprint)
        if state is not None and now - state.last_alerted_at < self._cooldown_seconds:
            state.suppressed_count += 1
            self._fingerprints.move_to_end(event.fingerprint)
            return

        cutoff = now - self._burst_window_seconds
        while self._recent_alert_timestamps and self._recent_alert_timestamps[0] <= cutoff:
            self._recent_alert_timestamps.popleft()

        if len(self._recent_alert_timestamps) >= self._max_alerts_per_window:
            if state is not None:
                state.suppressed_count += 1
            return

        suppressed = state.suppressed_count if state is not None else 0
        try:
            self._queue.put_nowait((event, suppressed))
        except asyncio.QueueFull:
            if state is not None:
                state.suppressed_count += 1
                self._fingerprints.move_to_end(event.fingerprint)
            return

        self._fingerprints[event.fingerprint] = _FingerprintState(
            last_alerted_at=now,
            suppressed_count=0,
        )
        self._fingerprints.move_to_end(event.fingerprint)
        while len(self._fingerprints) > self._max_tracked_fingerprints:
            self._fingerprints.popitem(last=False)
        self._recent_alert_timestamps.append(now)

    async def _worker(
        self,
        *,
        queue: asyncio.Queue[tuple[ErrorAlertEvent, int] | None],
        session: aiohttp.ClientSession,
    ) -> None:
        while True:
            item = await queue.get()
            try:
                if item is None:
                    break
                event, suppressed_count = item
                try:
                    payload = build_alert_embed_payload(
                        event=event,
                        suppressed_count=suppressed_count,
                        hostname=self._hostname,
                    )
                    async with session.post(
                        self._webhook_url,
                        json=payload,
                        headers={"User-Agent": WEBHOOK_USER_AGENT},
                    ) as response:
                        if response.status >= 400:
                            raw_body = await response.text()
                            body_preview = redact_sensitive_text(
                                text=raw_body[:1000],
                                extra_secrets=self._extra_secrets(),
                            )[:200]
                            _internal_logger.warning(
                                "Discord error alert webhook returned HTTP %s: %s",
                                response.status,
                                body_preview,
                            )
                except (aiohttp.ClientError, TimeoutError, OSError) as err:
                    err_text = f"{type(err).__qualname__}: {err}" if str(err) else type(err).__qualname__
                    sanitized_err = redact_sensitive_text(
                        text=err_text,
                        extra_secrets=self._extra_secrets(),
                    )
                    _internal_logger.warning("Failed to deliver Discord error alert webhook: %s", sanitized_err)
                except Exception as err:
                    formatted_tb = "".join(traceback.format_exception(type(err), err, err.__traceback__)).strip()
                    sanitized_tb = redact_sensitive_text(
                        text=formatted_tb,
                        extra_secrets=self._extra_secrets(),
                    )
                    _internal_logger.error(
                        "Unexpected error delivering Discord error alert webhook:\n%s",
                        sanitized_tb,
                    )
            finally:
                queue.task_done()

    async def aclose(self, *, drain_timeout: float = DEFAULT_CLOSE_DRAIN_TIMEOUT_SECONDS) -> None:
        """Detaches the handler, drains queued alerts within `drain_timeout`, and closes owned HTTP resources."""
        if (
            self._closed
            and self._worker_task is None
            and (self._session is None or not self._owns_session or self._session.closed)
        ):
            return

        self._closed = True
        if self._attached_logger is not None:
            self._attached_logger.removeHandler(self)
            self._attached_logger = None

        worker_task = self._worker_task
        queue = self._queue
        self._worker_task = None
        self._queue = None
        self._loop = None

        try:
            if worker_task is not None:
                if not worker_task.done():
                    if queue is not None:
                        try:
                            queue.put_nowait(None)
                        except asyncio.QueueFull:
                            worker_task.cancel()
                    else:
                        worker_task.cancel()
                try:
                    await asyncio.wait_for(worker_task, timeout=drain_timeout)
                except TimeoutError:
                    if not worker_task.done():
                        worker_task.cancel()
                        try:
                            await worker_task
                        except asyncio.CancelledError:
                            current_task = asyncio.current_task()
                            if current_task is not None and current_task.cancelling() > 0:
                                raise
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling() > 0:
                        if not worker_task.done():
                            worker_task.cancel()
                        raise
        finally:
            if self._session is not None and self._owns_session and not self._session.closed:
                await self._session.close()

            super().close()
