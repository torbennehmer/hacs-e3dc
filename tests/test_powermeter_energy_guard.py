"""Tests for the energy counter guard of additional powermeters."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from e3dc._rscpTags import PowermeterType
from homeassistant.components.sensor import SensorStateClass
import pytest

from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

KEY = "additional-consumption-4"
PHASES = ("L1", "L2", "L3")


def _make_proxy(
    state_class: SensorStateClass = SensorStateClass.TOTAL_INCREASING,
) -> E3DCProxy:
    """Build a proxy with one additional powermeter and no connection."""
    proxy = E3DCProxy.__new__(E3DCProxy)
    proxy._energy_last = {}
    proxy._energy_drops = {}
    proxy._energy_zero_polls = {}
    proxy.e3dc = MagicMock()
    proxy.e3dc_config = {
        "powermeters": [
            {
                "index": 4,
                "type": PowermeterType.PM_TYPE_ADDITIONAL_CONSUMPTION.value,
                "key": KEY,
                "negate-measure": False,
                "total-state-class": state_class,
            }
        ]
    }
    proxy._pvi_phase_metrics = lambda index: {
        "power": None,
        "voltage": None,
        "current": None,
    }
    proxy._pvi_aux_metrics = dict
    return proxy


def _poll(proxy: E3DCProxy, energy: dict[str, float | None]) -> dict[str, Any]:
    """Poll the proxy once with the given per-phase energy counters (Wh)."""
    proxy.e3dc.get_powermeters_data.return_value = [
        {
            "index": 4,
            "type": PowermeterType.PM_TYPE_ADDITIONAL_CONSUMPTION.value,
            "power": dict.fromkeys(PHASES, 100.0),
            "energy": energy,
            "voltage": dict.fromkeys(PHASES, 230.0),
        }
    ]
    return proxy.get_powermeters_data()


NORMAL = {"L1": 9_000_000.0, "L2": 9_000_000.0, "L3": 9_000_000.0}


def test_normal_readings_pass() -> None:
    """Plausible readings are reported unchanged."""
    result = _poll(_make_proxy(), NORMAL)
    assert result[f"{KEY}-total"] == pytest.approx(27_000_000.0)
    assert result[f"{KEY}-energy-l1"] == pytest.approx(9_000_000.0)


@pytest.mark.parametrize("bad", [0.0, 1.0, -1.0])
def test_single_poll_phase_dip_is_unknown(bad: float) -> None:
    """One phase reporting 0 or 1 Wh for one poll makes total and phase unknown."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)

    result = _poll(proxy, {**NORMAL, "L2": bad})
    assert result[f"{KEY}-total"] is None
    assert result[f"{KEY}-energy-l2"] is None
    assert result[f"{KEY}-energy-l1"] == pytest.approx(9_000_000.0)

    result = _poll(proxy, {key: value + 10 for key, value in NORMAL.items()})
    assert result[f"{KEY}-total"] == pytest.approx(27_000_030.0)
    assert result[f"{KEY}-energy-l2"] == pytest.approx(9_000_010.0)


def test_total_drop_without_bad_phase_is_unknown() -> None:
    """A drop below 90 % of the last total is suppressed for a single poll."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)

    result = _poll(proxy, {**NORMAL, "L3": 5_000.0})
    assert result[f"{KEY}-total"] is None
    assert result[f"{KEY}-energy-l3"] is None

    result = _poll(proxy, NORMAL)
    assert result[f"{KEY}-total"] == pytest.approx(27_000_000.0)


@pytest.mark.parametrize("bad", [0.0, 1.0, None])
def test_first_poll_after_restart(bad: float | None) -> None:
    """Without a previous value, a phase of 0/1 Wh or missing still blocks the total."""
    result = _poll(_make_proxy(), {**NORMAL, "L1": bad})
    assert result[f"{KEY}-total"] is None
    assert result[f"{KEY}-energy-l1"] is None
    assert result[f"{KEY}-energy-l2"] == pytest.approx(9_000_000.0)


def test_real_reset_is_accepted_after_tolerance() -> None:
    """A persistent lower value is accepted as a genuine counter reset."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)

    reset = {"L1": 100.0, "L2": 100.0, "L3": 100.0}
    results = [
        _poll(proxy, reset)[f"{KEY}-total"]
        for _ in range(E3DCProxy.ENERGY_DROP_TOLERANCE)
    ]
    assert results[:-1] == [None] * (E3DCProxy.ENERGY_DROP_TOLERANCE - 1)
    assert results[-1] == pytest.approx(300.0)

    assert _poll(proxy, {"L1": 110.0, "L2": 110.0, "L3": 110.0})[
        f"{KEY}-total"
    ] == pytest.approx(330.0)


def test_slow_reverse_flow_is_not_suppressed() -> None:
    """A counter running slowly backwards (200 W, 10 s polls) stays available."""
    proxy = _make_proxy()
    step = 200 * 10 / 3600  # Wh per poll and phase
    energy = dict(NORMAL)
    unknown = 0
    for _ in range(121):
        energy = {phase: value - step for phase, value in energy.items()}
        if _poll(proxy, energy)[f"{KEY}-total"] is None:
            unknown += 1
    assert unknown == 0
    assert all(drops == 0 for drops in proxy._energy_drops.values())


def test_total_state_class_meters_are_not_guarded() -> None:
    """Meters with state class total keep reporting raw values."""
    proxy = _make_proxy(SensorStateClass.TOTAL)
    _poll(proxy, NORMAL)
    result = _poll(proxy, {**NORMAL, "L2": 0.0})
    assert result[f"{KEY}-total"] == pytest.approx(18_000_000.0)
    assert result[f"{KEY}-energy-l2"] == pytest.approx(0.0)


def test_unused_phase_becomes_available_after_restart() -> None:
    """A phase that stays at 0 (unused) blocks the total only briefly."""
    proxy = _make_proxy()
    unused = {"L1": 9_000_000.0, "L2": 2_000_000.0, "L3": 0.0}
    results = [
        _poll(proxy, unused)[f"{KEY}-total"]
        for _ in range(E3DCProxy.ENERGY_ZERO_CONFIRM_POLLS)
    ]
    assert results[:-1] == [None] * (E3DCProxy.ENERGY_ZERO_CONFIRM_POLLS - 1)
    assert results[-1] == pytest.approx(11_000_000.0)

    result = _poll(proxy, {**unused, "L1": 9_000_010.0})
    assert result[f"{KEY}-total"] == pytest.approx(11_000_010.0)
    assert result[f"{KEY}-energy-l3"] == pytest.approx(0.0)


def test_single_poll_glitch_after_restart_never_reaches_total() -> None:
    """A near-zero phase on the first poll is not used, the real value is."""
    proxy = _make_proxy()
    assert _poll(proxy, {**NORMAL, "L2": 1.0})[f"{KEY}-total"] is None
    result = _poll(proxy, NORMAL)
    assert result[f"{KEY}-total"] == pytest.approx(27_000_000.0)
    assert result[f"{KEY}-energy-l2"] == pytest.approx(9_000_000.0)
