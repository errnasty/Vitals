"""What day it is for one person.

Singapore's morning is still yesterday in UTC, so a sync that asks for "today" in UTC
fetches the wrong day for the first eight hours of it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo("UTC")


def is_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return bool(name)


def today(timezone: str | None) -> date:
    return datetime.now(zone(timezone)).date()


def day_of(moment: datetime, timezone: str | None) -> date:
    aware = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return aware.astimezone(zone(timezone)).date()


def bounds(start: date, end: date, timezone: str | None) -> tuple[datetime, datetime]:
    """The half-open instant range covering whole local days, both ends included."""
    from datetime import time, timedelta

    tz = zone(timezone)
    return (
        datetime.combine(start, time.min, tz),
        datetime.combine(end + timedelta(days=1), time.min, tz),
    )
