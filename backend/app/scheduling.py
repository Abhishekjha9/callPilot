"""Time-zone-aware appointment slot computation.

All stored timestamps are UTC. Working hours and exceptions are wall-clock times in the business time zone.
Daylight-saving rules:
  * A local start time that does not exist (spring-forward gap) is skipped.
  * An ambiguous local start time (fall-back overlap) resolves to its first occurrence (fold=0).
  * Every slot lasts exactly ``duration_minutes`` of elapsed time and must end within its working window.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

UTC = timezone.utc
DAY_MINUTES = 24 * 60


@lru_cache(maxsize=1)
def _zones():
    return frozenset(available_timezones())


def zone(name: str) -> ZoneInfo:
    if name != "UTC" and name not in _zones():
        raise ValueError("Unknown time zone.")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Unknown time zone.") from None


def minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def clock(value: int) -> time:
    return time(value // 60, value % 60)


def local_to_utc(day: date, at: time, tz: ZoneInfo) -> datetime | None:
    """Convert a wall-clock time to UTC, or return None if it does not exist on that day."""
    local = datetime.combine(day, at, tzinfo=tz).replace(fold=0)
    result = local.astimezone(UTC)
    if result.astimezone(tz).replace(tzinfo=None) != local.replace(tzinfo=None):
        return None
    return result


def _merge(intervals):
    merged = []
    for start, end in sorted(i for i in intervals if i[0] < i[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract(intervals, cut):
    result = []
    for start, end in intervals:
        if cut[1] <= start or cut[0] >= end:
            result.append((start, end))
            continue
        if start < cut[0]:
            result.append((start, cut[0]))
        if cut[1] < end:
            result.append((cut[1], end))
    return result


@dataclass(frozen=True)
class Window:
    weekday: int
    start: time
    end: time


@dataclass(frozen=True)
class Exception_:
    day: date
    kind: str  # "closed" or "open"
    start: time | None = None
    end: time | None = None


@dataclass(frozen=True)
class Settings:
    timezone: str
    duration_minutes: int
    min_notice_minutes: int
    horizon_days: int


def working_windows(day: date, rules, exceptions) -> list[tuple[int, int]]:
    """Return merged [start, end) minute-of-day intervals that are open on a local date."""
    intervals = [(minutes(r.start), minutes(r.end)) for r in rules if r.weekday == day.weekday()]
    todays = [e for e in exceptions if e.day == day]
    if any(e.kind == "closed" and e.start is None for e in todays):
        return []
    intervals += [(minutes(e.start), minutes(e.end)) for e in todays if e.kind == "open"]
    intervals = _merge(intervals)
    for e in todays:
        if e.kind == "closed":
            intervals = _subtract(intervals, (minutes(e.start), minutes(e.end)))
    return intervals


def today_in(settings: Settings, now: datetime) -> date:
    return now.astimezone(zone(settings.timezone)).date()


def slots(day: date, settings: Settings, rules, exceptions, busy, now: datetime) -> list[tuple[datetime, datetime]]:
    """Free (start, end) UTC slots on a local date, excluding busy UTC intervals and notice/horizon limits."""
    tz = zone(settings.timezone)
    length = timedelta(minutes=settings.duration_minutes)
    earliest = now + timedelta(minutes=settings.min_notice_minutes)
    latest_day = today_in(settings, now) + timedelta(days=settings.horizon_days)
    if day > latest_day or day < today_in(settings, now):
        return []
    found = []
    for window_start, window_end in working_windows(day, rules, exceptions):
        cursor = window_start
        while cursor + settings.duration_minutes <= window_end:
            start = local_to_utc(day, clock(cursor), tz)
            cursor += settings.duration_minutes
            if start is None:
                continue
            end = start + length
            local_end = end.astimezone(tz)
            end_minutes = minutes(local_end.time()) if local_end.date() == day else DAY_MINUTES
            if end_minutes > window_end or start < earliest:
                continue
            if any(start < b_end and b_start < end for b_start, b_end in busy):
                continue
            found.append((start, end))
    return found


def day_bounds(day: date, settings: Settings) -> tuple[datetime, datetime]:
    """A UTC range that safely covers the whole local day (used to fetch busy intervals)."""
    tz = zone(settings.timezone)
    start = datetime.combine(day, time(0), tzinfo=tz).astimezone(UTC) - timedelta(hours=1)
    return start, start + timedelta(hours=27)


def describe(start: datetime, settings: Settings) -> str:
    """Spoken form, e.g. 'Tuesday, December 8 at 3:00 PM IST'."""
    local = start.astimezone(zone(settings.timezone))
    hour = local.strftime("%I").lstrip("0") or "12"
    label = f"{local:%A}, {local:%B} {local.day} at {hour}:{local:%M} {local:%p}"
    abbreviation = local.tzname() or ""
    return f"{label} {abbreviation}" if abbreviation.isalpha() else f"{label} ({settings.timezone.replace('_', ' ')} time)"


def local_label(start: datetime, settings: Settings) -> str:
    local = start.astimezone(zone(settings.timezone))
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local:%M} {local:%p}"
