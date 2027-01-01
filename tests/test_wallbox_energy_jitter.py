"""Tests for small backward steps of the wallbox energy counters (#241)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy


def _make_proxy() -> E3DCProxy:
    """Build a proxy without a connection."""
    proxy = E3DCProxy.__new__(E3DCProxy)
    proxy._wallbox_energy_last = {}
    proxy.e3dc = MagicMock()
    return proxy


def _poll(proxy: E3DCProxy, net: int, sun: int = 0, index: int = 0) -> dict[str, Any]:
    """Poll one wallbox once with the given energy counters (Wh)."""
    proxy.e3dc.get_wallbox_data.return_value = {
        "index": index,
        "energyNet": net,
        "energySun": sun,
        "energyAll": net + sun,
    }
    return proxy.get_wallbox_data(index)


def test_one_wh_step_back_keeps_last_value() -> None:
    """The step from the issue is hidden and counting continues afterwards."""
    proxy = _make_proxy()
    readings = [29475, 29476, 29475, 29476, 29477]
    assert [_poll(proxy, net)["energyNet"] for net in readings] == [
        29475,
        29476,
        29476,
        29476,
        29477,
    ]


def test_slow_decrease_is_not_hidden_forever() -> None:
    """Steps are compared with the reported value, so they cannot add up."""
    proxy = _make_proxy()
    _poll(proxy, 1000)
    values = [_poll(proxy, 1000 - step)["energyNet"] for step in range(1, 13)]
    assert values == [1000] * 10 + [989, 989]


def test_large_drop_is_passed_on() -> None:
    """A counter reset is still reported."""
    proxy = _make_proxy()
    _poll(proxy, 29476)
    assert _poll(proxy, 0)["energyNet"] == 0
    assert _poll(proxy, 5)["energyNet"] == 5


def test_counters_and_wallboxes_are_independent() -> None:
    """Each counter of each wallbox has its own last value."""
    proxy = _make_proxy()
    _poll(proxy, 100, 200)
    assert _poll(proxy, 98, 199, index=1)["energyNet"] == 98
    result = _poll(proxy, 99, 205)
    assert result["energyNet"] == 100
    assert result["energySun"] == 205
    assert result["energyAll"] == 304


def test_missing_counters_are_left_alone() -> None:
    """A wallbox without energy data does not raise or gain keys."""
    proxy = _make_proxy()
    proxy.e3dc.get_wallbox_data.return_value = {"index": 0}
    assert proxy.get_wallbox_data(0) == {"index": 0}
