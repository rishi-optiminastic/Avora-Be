"""When a routine on a clock is due. Pure: a time, a timezone, a date.

Kept away from the database on purpose. "Did it already fire today?" is the
question that decides whether a sheet gets one row or two, and a rule that
small should be readable and testable with nothing but a clock.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_time(value: str) -> time | None:
    """`"09:00"` as a time, or None when it is not one."""
    match = _HHMM.match(value.strip())
    return time(int(match.group(1)), int(match.group(2))) if match else None


def zone_of(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def local_now(timezone: str, now: datetime | None = None) -> datetime | None:
    zone = zone_of(timezone)
    if zone is None:
        return None
    return (now or datetime.now(UTC)).astimezone(zone)


def due_on(
    *,
    schedule_time: str | None,
    days: list[int],
    timezone: str,
    last_fired: date | None,
    now: datetime | None = None,
) -> date | None:
    """The local date this routine should fire for right now, or None.

    Fires once per local day, at or after its time, on its weekdays. A worker
    that was down at nine fires it when it comes back the same day rather
    than skipping the day; it never fires for a day that has already passed.
    """
    at = parse_time(schedule_time or "")
    here = local_now(timezone, now)
    if at is None or here is None:
        return None
    today = here.date()
    if last_fired is not None and last_fired >= today:
        return None
    if days and today.weekday() not in days:
        return None
    return today if here.time() >= at else None


def already_past(schedule_time: str, timezone: str, now: datetime | None = None) -> date | None:
    """Today's local date if the time has gone by, else None.

    Stored as the "last fired" date when a schedule is saved, so setting
    "09:00" at three in the afternoon starts tomorrow instead of firing the
    moment it is saved - nobody setting up a daily job expects that.
    """
    at = parse_time(schedule_time)
    here = local_now(timezone, now)
    if at is None or here is None:
        return None
    return here.date() if here.time() >= at else None
