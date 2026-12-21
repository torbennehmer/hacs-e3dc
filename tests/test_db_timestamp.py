"""Tests for daily statistics timestamp handling."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.e3dc_rscp import coordinator as coordinator_module


@pytest.mark.parametrize(
    ("timezone", "offset"),
    [
        ("Europe/Berlin", 3600),
        ("Europe/Berlin", 7200),
        ("UTC", 0),
        ("America/New_York", -18000),
        ("Australia/Sydney", 39600),
    ],
)
def test_day_timestamp_uses_local_midnight_without_double_offset(
    coordinator, monkeypatch, timezone, offset
):
    """Local midnight is already a proper UTC epoch in Home Assistant."""
    midnight = datetime(2026, 1, 15, 0, 0, tzinfo=ZoneInfo(timezone))
    monkeypatch.setattr(coordinator_module, "start_of_local_day", lambda: midnight)
    monkeypatch.setattr(
        coordinator_module, "as_timestamp", lambda value: value.timestamp()
    )
    coordinator._timezone_offset = offset

    result = coordinator._get_db_data_day_timestamp()

    assert result == int(midnight.timestamp())
