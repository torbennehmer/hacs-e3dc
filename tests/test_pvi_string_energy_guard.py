"""Tests for the energy counter guard of the PV strings."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

STRING_1 = "pvi-string-1-energy"
STRING_2 = "pvi-string-2-energy"


def _make_proxy() -> E3DCProxy:
    """Build a proxy for an inverter with two strings and no connection."""
    proxy = E3DCProxy.__new__(E3DCProxy)
    proxy._energy_last = {}
    proxy._energy_drops = {}
    proxy._energy_zero_polls = {}
    proxy.pvi_string_count = lambda: 2
    return proxy


def _poll(proxy: E3DCProxy, *energy: float | None) -> dict[str, Any]:
    """Poll the proxy once with the given energy counter (Wh) per string."""
    proxy._pvi_string_metrics = lambda index: {
        "power": 0.0,
        "voltage": 12.5,
        "current": 0.0,
        "energy": energy[index],
    }
    return proxy.get_pvi_strings_data()


@pytest.mark.parametrize("polls", [1, 2, 3])
def test_short_zero_is_unknown(polls: int) -> None:
    """A counter that reads 0 for a few polls is unknown, then continues."""
    proxy = _make_proxy()
    result = _poll(proxy, 9_000_000.0, 7_000_000.0)
    assert result[STRING_1] == pytest.approx(9_000_000.0)
    assert result[STRING_2] == pytest.approx(7_000_000.0)

    for _ in range(polls):
        result = _poll(proxy, 0.0, 0.0)
        assert result[STRING_1] is None
        assert result[STRING_2] is None

    result = _poll(proxy, 9_000_000.0, 7_000_000.0)
    assert result[STRING_1] == pytest.approx(9_000_000.0)
    assert result[STRING_2] == pytest.approx(7_000_000.0)


def test_only_energy_is_guarded() -> None:
    """Power, voltage and current are reported as read, also during a dip."""
    proxy = _make_proxy()
    _poll(proxy, 9_000_000.0, 7_000_000.0)
    result = _poll(proxy, 0.0, 0.0)
    assert result["pvi-string-1-power"] == pytest.approx(0.0)
    assert result["pvi-string-1-voltage"] == pytest.approx(12.5)
    assert result["pvi-string-1-current"] == pytest.approx(0.0)


def test_strings_are_independent() -> None:
    """A dip on one string does not affect the other one."""
    proxy = _make_proxy()
    _poll(proxy, 9_000_000.0, 7_000_000.0)
    result = _poll(proxy, 0.0, 7_000_010.0)
    assert result[STRING_1] is None
    assert result[STRING_2] == pytest.approx(7_000_010.0)


def test_missing_reading_stays_unknown() -> None:
    """A missing counter is unknown and does not disturb the next reading."""
    proxy = _make_proxy()
    _poll(proxy, 9_000_000.0, 7_000_000.0)
    assert _poll(proxy, None, 7_000_000.0)[STRING_1] is None
    result = _poll(proxy, 9_000_010.0, 7_000_000.0)
    assert result[STRING_1] == pytest.approx(9_000_010.0)


def test_real_reset_is_accepted_after_tolerance() -> None:
    """A persistent lower value is accepted as a genuine counter reset."""
    proxy = _make_proxy()
    _poll(proxy, 9_000_000.0, 7_000_000.0)
    results = [
        _poll(proxy, 100.0, 7_000_000.0)[STRING_1]
        for _ in range(E3DCProxy.ENERGY_DROP_TOLERANCE)
    ]
    assert results[:-1] == [None] * (E3DCProxy.ENERGY_DROP_TOLERANCE - 1)
    assert results[-1] == pytest.approx(100.0)


def test_unused_string_becomes_available_after_restart() -> None:
    """A string that stays at 0 (unused) is unknown only for the first polls."""
    proxy = _make_proxy()
    results = [
        _poll(proxy, 9_000_000.0, 0.0)[STRING_2]
        for _ in range(E3DCProxy.ENERGY_DROP_TOLERANCE + 1)
    ]
    unknown = E3DCProxy.ENERGY_DROP_TOLERANCE - 1
    assert results[:unknown] == [None] * unknown
    assert results[unknown:] == [pytest.approx(0.0)] * 2


@pytest.mark.parametrize("polls", [1, 3, 6])
def test_short_zero_after_restart_is_unknown(polls: int) -> None:
    """A 0 on the first polls is not reported, the real value is."""
    proxy = _make_proxy()
    for _ in range(polls):
        assert _poll(proxy, 0.0, 7_000_000.0)[STRING_1] is None
    result = _poll(proxy, 9_000_000.0, 7_000_000.0)
    assert result[STRING_1] == pytest.approx(9_000_000.0)
