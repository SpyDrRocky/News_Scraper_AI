"""Timezone-aware date parsing and time-window filtering for news articles."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime
import re

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get_local_timezone() -> tzinfo:
    """Return the system's current local timezone."""
    return datetime.now().astimezone().tzinfo or timezone.utc


def local_midnight_today(now: datetime | None = None) -> datetime:
    """Return today's 00:00:00 in the local timezone (or `now`'s timezone)."""
    current = now.astimezone() if now is not None else datetime.now().astimezone()
    return current.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_timestamp_utc(raw: str | None, fallback_tz: tzinfo | None = None) -> tuple[datetime | None, bool]:
    """Parse an RSS/ISO/date-only timestamp into UTC.

    Returns (utc_datetime_or_None, is_date_only).
    When `is_date_only` is True, the string carried no time-of-day (e.g. '2026-12-31').
    """
    if not raw or not raw.strip():
        return None, False

    value = raw.strip()
    tz = fallback_tz or get_local_timezone()

    if _DATE_ONLY_RE.match(value):
        d = date.fromisoformat(value)
        dt = datetime.combine(d, time.min, tzinfo=tz).astimezone(timezone.utc)
        return dt, True

    # Try ISO-8601 (handles 'Z', '+05:30', space separator)
    try:
        iso_candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(timezone.utc), False
    except ValueError:
        pass

    # Try RFC-2822 / RSS pubDate (e.g. 'Thu, 31 Dec 2026 11:30:00 GMT')
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(timezone.utc), False
    except (TypeError, ValueError):
        pass

    # Fallback common date formats
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%d %b %Y %H:%M:%S", "%d %b %Y"):
        try:
            dt = datetime.strptime(value, fmt)
            is_date_only = "%H" not in fmt
            dt = dt.replace(tzinfo=tz).astimezone(timezone.utc)
            return dt, is_date_only
        except ValueError:
            continue

    return None, False


def is_within_window(
    published_raw: str | None,
    since_utc: datetime,
    until_utc: datetime | None = None,
    local_tz: tzinfo | None = None,
) -> bool:
    """Return True if an article's publish time falls within [since_utc, until_utc].

    - Unknown/missing publish dates return True so un-dated breaking articles are not silently dropped.
    - Date-only strings (e.g. '2026-12-31') match if that local calendar day >= since_local.date().
    """
    tz = local_tz or get_local_timezone()
    parsed_utc, is_date_only = parse_timestamp_utc(published_raw, fallback_tz=tz)
    if parsed_utc is None:
        return True

    if is_date_only:
        article_local_date = parsed_utc.astimezone(tz).date()
        since_local_date = since_utc.astimezone(tz).date()
        if article_local_date < since_local_date:
            return False
        if until_utc is not None and article_local_date > until_utc.astimezone(tz).date():
            return False
        return True

    if parsed_utc < since_utc:
        return False
    if until_utc is not None and parsed_utc > until_utc:
        return False
    return True


def apply_overlap(since_utc: datetime, overlap_minutes: int = 5) -> datetime:
    """Shift `since_utc` slightly earlier to avoid missing boundary-minute articles."""
    if overlap_minutes <= 0:
        return since_utc
    return since_utc - timedelta(minutes=overlap_minutes)
