from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final

import aiohttp
import discord
from dotenv import load_dotenv

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from data.client import close_client, init_client, is_configured_database_url  # noqa: E402
from services.metrics import (  # noqa: E402
    WEBHOOK_REPORT_USERNAME,
    ReportUserTypeFilter,
    build_usage_report,
    build_usage_report_embed,
    build_usage_report_webhook_payload,
    format_usage_report_text,
    parse_report_user_type_filter,
    usage_report_to_dict,
)
from utils.alerting import (  # noqa: E402
    get_alert_webhook_url,
    is_configured_alert_webhook_url,
    redact_sensitive_text,
)

METRICS_WEBHOOK_ENV_VAR: Final[str] = "METRICS_WEBHOOK_URL"
DEFAULT_REPORT_DAYS: Final[int] = 30
WEBHOOK_TIMEOUT_SECONDS: Final[float] = 10.0


@dataclass(frozen=True, slots=True)
class ReportCliOptions:
    """Validated CLI arguments for `scripts/metrics_report.py`."""

    start_day: date
    end_day: date
    user_type_filter: ReportUserTypeFilter
    server_id: int | None
    output_format: str
    webhook_url: str | None
    dry_run: bool


def _parse_iso_day(raw: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"Invalid ISO date {raw!r}; expected YYYY-MM-DD.") from err


def _parse_positive_int(raw: str) -> int:
    try:
        value = int(raw.strip())
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got {raw!r}.") from err
    if value <= 0:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got {raw!r}.")
    return value


def _parse_user_type_arg(raw: str) -> ReportUserTypeFilter:
    try:
        return parse_report_user_type_filter(raw=raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from err


def build_arg_parser() -> argparse.ArgumentParser:
    """Constructs the argument parser for `scripts/metrics_report.py`."""
    parser = argparse.ArgumentParser(
        description="Generate a grouchibot usage, retention, and engineering efficiency report.",
    )
    parser.add_argument(
        "--days",
        type=_parse_positive_int,
        default=None,
        help=(
            f"Number of trailing UTC days ending today "
            f"(default: {DEFAULT_REPORT_DAYS}; mutually exclusive with --start/--end)."
        ),
    )
    parser.add_argument(
        "--start",
        type=_parse_iso_day,
        default=None,
        help="Inclusive UTC start date (YYYY-MM-DD). Must be paired with --end.",
    )
    parser.add_argument(
        "--end",
        type=_parse_iso_day,
        default=None,
        help="Inclusive UTC end date (YYYY-MM-DD). Must be paired with --start.",
    )
    parser.add_argument(
        "--user-type",
        type=_parse_user_type_arg,
        default=ReportUserTypeFilter.ALL,
        help="Filter counters/actors by user type: all (default), regular, admin, or non-system.",
    )
    parser.add_argument(
        "--server-id",
        type=_parse_positive_int,
        default=None,
        help="Optional Discord server snowflake ID filter.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "webhook"),
        default="text",
        dest="output_format",
        help="Output format: text (default), json, or webhook.",
    )
    parser.add_argument(
        "--webhook-url",
        default=None,
        help=f"Discord webhook URL for --format webhook (defaults to {METRICS_WEBHOOK_ENV_VAR} or ALERT_WEBHOOK_URL).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --format webhook, print the JSON payload without sending an HTTP request.",
    )
    parser.add_argument(
        "--exclude-today",
        action="store_true",
        help="With --days (or default window), end on yesterday's completed UTC day instead of today.",
    )
    return parser


def resolve_cli_options(
    argv: Sequence[str] | None = None,
    *,
    today: date | None = None,
) -> ReportCliOptions:
    """Parses and validates CLI arguments into `ReportCliOptions`."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    has_start = args.start is not None
    has_end = args.end is not None
    if has_start != has_end:
        parser.error("--start and --end must be provided together.")
    if args.days is not None and has_start:
        parser.error("--days cannot be combined with --start/--end.")
    if args.exclude_today and has_start:
        parser.error("--exclude-today cannot be combined with --start/--end.")

    resolved_today = today if today is not None else datetime.now(UTC).date()
    if has_start and has_end:
        start_day = args.start
        end_day = args.end
        if start_day > end_day:
            parser.error("--start must be on or before --end.")
    else:
        days = DEFAULT_REPORT_DAYS if args.days is None else args.days
        end_day = resolved_today - timedelta(days=1) if args.exclude_today else resolved_today
        start_day = end_day - timedelta(days=days - 1)

    return ReportCliOptions(
        start_day=start_day,
        end_day=end_day,
        user_type_filter=args.user_type,
        server_id=args.server_id,
        output_format=args.output_format,
        webhook_url=args.webhook_url,
        dry_run=bool(args.dry_run),
    )


def resolve_metrics_webhook_url(*, explicit_url: str | None) -> str:
    """Resolves and validates the webhook URL for `--format webhook`."""
    candidate = (
        explicit_url.strip()
        if explicit_url is not None and explicit_url.strip()
        else os.getenv(METRICS_WEBHOOK_ENV_VAR, "").strip() or get_alert_webhook_url()
    )
    if not is_configured_alert_webhook_url(candidate):
        raise ValueError(
            "A valid Discord webhook URL is required for --format webhook "
            f"(pass --webhook-url or set {METRICS_WEBHOOK_ENV_VAR} / ALERT_WEBHOOK_URL)."
        )
    return candidate


async def post_webhook_embed(*, webhook_url: str, embed: discord.Embed) -> None:
    """Posts a `discord.Embed` to a Discord webhook URL with rate-limit handling and secret redaction."""
    timeout = aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            webhook = discord.Webhook.from_url(webhook_url, session=session)
            await webhook.send(
                embed=embed,
                username=WEBHOOK_REPORT_USERNAME,
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError, OSError) as err:
        sanitized_err = redact_sensitive_text(
            text=str(err) or type(err).__qualname__,
            extra_secrets=(webhook_url,),
        )
        raise RuntimeError(f"Failed to deliver Discord metrics webhook: {sanitized_err}") from None


async def run_report(*, options: ReportCliOptions) -> int:
    """Executes the metrics report query and writes output or posts the Discord webhook."""
    if not is_configured_database_url():
        print("Error: DATABASE_URL is not configured in .env or environment.", file=sys.stderr)
        return 1

    webhook_url: str | None = None
    if options.output_format == "webhook" and not options.dry_run:
        try:
            webhook_url = resolve_metrics_webhook_url(explicit_url=options.webhook_url)
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 1

    init_client()
    try:
        report = await build_usage_report(
            start_day=options.start_day,
            end_day=options.end_day,
            user_type_filter=options.user_type_filter,
            server_id=options.server_id,
        )
    finally:
        await close_client()

    if options.output_format == "text":
        print(format_usage_report_text(report=report))
        return 0

    if options.output_format == "json":
        print(json.dumps(usage_report_to_dict(report=report), indent=2))
        return 0

    if options.dry_run:
        payload = build_usage_report_webhook_payload(report=report)
        print(json.dumps(payload, indent=2))
        return 0

    assert webhook_url is not None
    await post_webhook_embed(webhook_url=webhook_url, embed=build_usage_report_embed(report=report))
    print("Metrics report webhook delivered successfully.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for generating grouchibot usage reports."""
    load_dotenv()
    options = resolve_cli_options(argv)
    return asyncio.run(run_report(options=options))


if __name__ == "__main__":
    raise SystemExit(main())
