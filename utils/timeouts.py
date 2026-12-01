from datetime import UTC, datetime, timedelta


def _to_utc(*, dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def format_discord_timestamp(*, timestamp: datetime, style: str = "F") -> str:
    """Formats a datetime as a Discord localized timestamp tag (default `<t:epoch:F>`)."""
    utc_dt = _to_utc(dt=timestamp)
    return f"<t:{int(utc_dt.timestamp())}:{style}>"


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def get_expires_at(*, duration: timedelta, now: datetime | None = None) -> datetime:
    """Computes a whole-second UTC expiration timestamp for `duration`.

    Zeroes microseconds so the stored deadline matches second-precision Discord
    `<t:epoch:F>` tags and survives database BSON millisecond truncation unchanged.
    """
    base = datetime.now(UTC) if now is None else _to_utc(dt=now)
    return (base + duration).replace(microsecond=0)
