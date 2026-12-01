from datetime import UTC, datetime


def format_discord_timestamp(*, timestamp: datetime, style: str = "F") -> str:
    """Formats a datetime as a Discord localized timestamp tag (default `<t:epoch:F>`)."""
    utc_dt = timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    return f"<t:{int(utc_dt.timestamp())}:{style}>"


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."
