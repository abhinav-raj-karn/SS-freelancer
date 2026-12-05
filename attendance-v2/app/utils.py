"""Small time helpers used by attendance and payroll logic."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from .config import APP_TZ


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_local() -> datetime:
    return now_utc().astimezone(APP_TZ)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=APP_TZ)
    return parsed.astimezone(APP_TZ)


def parse_hhmm(value: str) -> time:
    hour, minute = (int(part) for part in value.split(":")[:2])
    return time(hour=hour, minute=minute)


def in_shift_window(moment: datetime, start: str, end: str, crosses_midnight: bool) -> bool:
    current = moment.hour * 60 + moment.minute
    start_minutes = parse_hhmm(start).hour * 60 + parse_hhmm(start).minute
    end_minutes = parse_hhmm(end).hour * 60 + parse_hhmm(end).minute
    if crosses_midnight:
        return current >= start_minutes or current < end_minutes
    return start_minutes <= current < end_minutes


def shift_datetime(work_date: date, hhmm: str, next_day: bool = False) -> datetime:
    day = work_date + timedelta(days=1) if next_day else work_date
    return datetime.combine(day, parse_hhmm(hhmm), tzinfo=APP_TZ)


def month_range(month: str) -> tuple[date, date]:
    """Return first and last date of a YYYY-MM string."""
    year, number = (int(part) for part in month.split("-")[:2])
    first = date(year, number, 1)
    if number == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, number + 1, 1) - timedelta(days=1)
    return first, last


def dates_in_month(month: str):
    first, last = month_range(month)
    current = first
    while current <= last:
        yield current
        current += timedelta(days=1)


def is_working_day(day: date) -> bool:
    return day.weekday() < 6  # Monday - Saturday
