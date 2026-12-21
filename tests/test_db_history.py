"""Tests for E3DC history database timestamp encoding."""

from __future__ import annotations

from datetime import datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zoneinfo import ZoneInfo

_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "e3dc_rscp"
    / "db_history.py"
)
_SPEC = spec_from_file_location("e3dc_db_history", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_DB_HISTORY = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_DB_HISTORY)

db_history_window = _DB_HISTORY.db_history_window
encode_db_timestamp = _DB_HISTORY.encode_db_timestamp
next_day_start = _DB_HISTORY.next_day_start
next_month_start = _DB_HISTORY.next_month_start
next_year_start = _DB_HISTORY.next_year_start


def test_december_2026_berlin_uses_encoded_month_and_year_starts() -> None:
    """December and 2026 starts match the live S10E encoding, not Unix midnight."""
    tz = ZoneInfo("Europe/Berlin")
    month_start = datetime(2026, 12, 1, tzinfo=tz)
    year_start = datetime(2026, 1, 1, tzinfo=tz)

    month_ts, month_span = db_history_window(
        month_start, next_month_start(month_start), 3600, 3600
    )
    year_ts, year_span = db_history_window(
        year_start, next_year_start(year_start), 3600, 3600
    )

    assert month_ts == 1796083200
    assert month_ts != 1796079600
    assert month_span == 31 * 86400
    assert year_ts == 1767225600
    assert year_ts != 1767222000
    assert year_span == 365 * 86400


def test_day_encoding_keeps_local_midnight_offset() -> None:
    """Daily queries keep the proven offset encoding."""
    midnight = datetime(2026, 12, 21, tzinfo=ZoneInfo("Europe/Berlin"))
    assert encode_db_timestamp(midnight, 3600) == 1797811200
    assert int(midnight.timestamp()) == 1797807600


def test_dst_month_span_uses_encoded_calendar_bounds() -> None:
    """March span stays 31 encoded days across the spring DST change."""
    tz = ZoneInfo("Europe/Berlin")
    month_start = datetime(2026, 3, 1, tzinfo=tz)
    next_start = next_month_start(month_start)
    start_ts, span = db_history_window(month_start, next_start, 3600, 7200)
    assert start_ts == encode_db_timestamp(month_start, 3600)
    assert span == 31 * 86400


def test_negative_offset_is_preserved() -> None:
    """West of UTC the encoded start moves backward, not by timedelta.seconds."""
    midnight = datetime(2026, 1, 15, tzinfo=ZoneInfo("America/New_York"))
    encoded = encode_db_timestamp(midnight, -18000)
    assert encoded == int(midnight.timestamp()) - 18000


def test_next_day_start_lands_on_local_midnight_across_dst() -> None:
    """The following local midnight is used on a 23 hour DST day."""
    start = datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Berlin"))
    nxt = next_day_start(start)
    assert nxt == datetime(2026, 3, 30, tzinfo=ZoneInfo("Europe/Berlin"))
