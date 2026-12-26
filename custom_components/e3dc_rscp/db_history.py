"""Helpers for E3DC history database timestamps."""

from __future__ import annotations

from datetime import datetime, timedelta


def encode_db_timestamp(local_start: datetime, offset_seconds: int) -> int:
    """Encode a local period start for the E3DC history database.

    The device stores history as local wall clock time encoded like UTC.
    """
    return int(local_start.timestamp()) + int(offset_seconds)


def next_day_start(day_start: datetime) -> datetime:
    """Return the local start of the following day."""
    next_day = day_start + timedelta(days=1)
    if day_start.tzinfo is not None:
        next_day = next_day.astimezone(day_start.tzinfo)
    return next_day.replace(hour=0, minute=0, second=0, microsecond=0)


def next_month_start(month_start: datetime) -> datetime:
    """Return the local start of the following month."""
    if month_start.month == 12:
        return month_start.replace(year=month_start.year + 1, month=1, day=1)
    return month_start.replace(month=month_start.month + 1, day=1)


def next_year_start(year_start: datetime) -> datetime:
    """Return the local start of the following year."""
    return year_start.replace(year=year_start.year + 1, month=1, day=1)


def db_history_window(
    local_start: datetime,
    next_start: datetime,
    start_offset_seconds: int,
    next_offset_seconds: int,
) -> tuple[int, int]:
    """Return encoded start timestamp and span for one history period."""
    start_ts = encode_db_timestamp(local_start, start_offset_seconds)
    next_ts = encode_db_timestamp(next_start, next_offset_seconds)
    return start_ts, next_ts - start_ts
