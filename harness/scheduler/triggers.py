"""Validation and calendar calculations for schedules."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ScheduleError(ValueError):
    pass


def utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ScheduleError("Specify a UTC offset for an absolute time.")
    return value.astimezone(UTC)


def stamp(value: datetime) -> str:
    return utc(value).isoformat(timespec="microseconds")


def parse_time(value: str) -> datetime:
    try:
        return utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (TypeError, ValueError, OverflowError) as error:
        raise ScheduleError("Invalid time. Use ISO 8601 with a UTC offset.") from error


def parse_local_time(value: str, zone: str) -> datetime:
    try:
        local = datetime.fromisoformat(value)
        if local.tzinfo is not None:
            raise ValueError("Expected a local time without offset")
        tz = timezone(zone)
        instant = local.replace(tzinfo=tz, fold=0).astimezone(UTC)
        if instant.astimezone(tz).replace(tzinfo=None) != local:
            raise ScheduleError("This local time does not exist in the selected time zone.")
        return instant
    except (TypeError, ValueError, OverflowError) as error:
        raise ScheduleError("Invalid local time for the selected time zone.") from error


def timezone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as error:
        raise ScheduleError("Invalid IANA time zone.") from error


def duration(value: str, *, minimum: int = 60) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,8})(s|m|h|d|w)", value or "")
    if not match:
        raise ScheduleError("Duration must be a positive number followed by s, m, h, d or w.")
    seconds = int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[match.group(2)]
    if not minimum <= seconds <= 10 * 366 * 86400:
        raise ScheduleError(f"Duration must be between {minimum} seconds and 10 years.")
    return seconds


def validate_cron(value: str) -> str:
    from croniter import CroniterBadDateError, CroniterBadCronError, croniter
    value = " ".join((value or "").split())
    # A five-field expression keeps the minimum granularity at one minute.
    if len(value.split()) != 5 or not croniter.is_valid(value):
        raise ScheduleError("Cron must be a valid five-field expression.")
    try:
        croniter(value, datetime.now(UTC), max_years_between_matches=10).get_next(datetime)
    except (ValueError, CroniterBadDateError, CroniterBadCronError) as error:
        raise ScheduleError("Cron has no occurrence within 10 years.") from error
    return value


def transition_window(instant: datetime, zone: ZoneInfo) -> timedelta:
    offsets = [(instant + timedelta(days=days)).astimezone(zone).utcoffset() for days in (-2, 0, 2)]
    return max(timedelta(hours=3), max(offsets) - min(offsets) + timedelta(hours=1))


def next_cron(value: str, zone: str, after: datetime) -> datetime:
    """Evaluate cron in local civil time, including both occurrences of a folded hour.

    A nonexistent local time is skipped. A repeated local time runs twice.
    """
    from croniter import CroniterBadDateError, CroniterBadCronError, croniter

    after = utc(after)
    tz = timezone(zone)
    local = after.astimezone(tz).replace(tzinfo=None)
    window = transition_window(after, tz)
    iterator = croniter(value, local - window, max_years_between_matches=10)
    best = None
    try:
        for _ in range(10000):
            candidate = iterator.get_next(datetime)
            if best is not None and candidate > local + window:
                break
            for fold in (0, 1):
                localized = candidate.replace(tzinfo=tz, fold=fold)
                instant = localized.astimezone(UTC)
                roundtrip = instant.astimezone(tz)
                if roundtrip.replace(tzinfo=None) == candidate and instant > after:
                    best = min(best, instant) if best else instant
        if best is None:
            raise ScheduleError("Could not find the next Cron occurrence.")
        return best
    except (ValueError, CroniterBadDateError, CroniterBadCronError) as error:
        raise ScheduleError("Could not calculate the next Cron occurrence.") from error


def previous_cron(value: str, zone: str, before: datetime) -> datetime:
    from croniter import CroniterBadDateError, CroniterBadCronError, croniter
    before = utc(before)
    tz = timezone(zone)
    local = before.astimezone(tz).replace(tzinfo=None)
    window = transition_window(before, tz)
    iterator = croniter(value, local + window, max_years_between_matches=10)
    best = None
    try:
        for _ in range(10000):
            candidate = iterator.get_prev(datetime)
            if best is not None and candidate < local - window:
                break
            for fold in (0, 1):
                instant = candidate.replace(tzinfo=tz, fold=fold).astimezone(UTC)
                if instant.astimezone(tz).replace(tzinfo=None) == candidate and instant <= before:
                    best = max(best, instant) if best else instant
        if best is None:
            raise ScheduleError("Could not find the preceding Cron occurrence.")
        return best
    except (ValueError, CroniterBadDateError, CroniterBadCronError) as error:
        raise ScheduleError("Could not calculate the preceding Cron occurrence.") from error


def next_after(kind: str, value: str, zone: str, after: datetime) -> datetime | None:
    if kind == "cron":
        return next_cron(value, zone, after)
    if kind == "interval":
        return utc(after) + timedelta(seconds=duration(value))
    return None
