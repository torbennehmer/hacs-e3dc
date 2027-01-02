"""Tests for the energy counter guard of the inverter AC energy."""

from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

NORMAL = (9_000_000.0, 8_000_000.0, 7_000_000.0)


def _make_proxy() -> E3DCProxy:
    """Build a proxy without a connection."""
    proxy = E3DCProxy.__new__(E3DCProxy)
    proxy._energy_last = {}
    proxy._energy_drops = {}
    proxy._energy_zero_polls = {}
    proxy.e3dc = MagicMock()
    return proxy


def _poll(
    proxy: E3DCProxy, values: tuple[float, ...], index: int = 0
) -> list[float | None]:
    """Poll one inverter once with the given energy counter (Wh) per phase."""
    proxy.e3dc.sendRequest.side_effect = [
        (
            "PVI_DATA",
            "Container",
            [("PVI_AC_ENERGY_ALL", "Container", [("PVI_VALUE", "Double64", value)])],
        )
        for value in values
    ]
    result = proxy.get_pvi_ac_energy_all(index)
    return [result[f"energy-l{phase}"] for phase in (1, 2, 3)]


def test_brief_zero_is_unknown() -> None:
    """A zero is reported as unknown, then the counters continue."""
    proxy = _make_proxy()
    assert _poll(proxy, NORMAL) == list(NORMAL)
    assert _poll(proxy, (0.0, 0.0, 0.0)) == [None, None, None]
    assert _poll(proxy, NORMAL) == list(NORMAL)


def test_phases_are_independent() -> None:
    """A dip on one phase does not affect the others."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)
    assert _poll(proxy, (0.0, *NORMAL[1:])) == [None, *NORMAL[1:]]


def test_inverters_are_independent() -> None:
    """A lower counter of a second inverter is not taken for a drop."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)
    assert _poll(proxy, (10.0, 20.0, 30.0), index=1) == [10.0, 20.0, 30.0]


def test_persistent_drop_is_accepted() -> None:
    """A counter that stays lower is accepted as a genuine reset."""
    proxy = _make_proxy()
    _poll(proxy, NORMAL)
    lower = (100.0, 100.0, 100.0)
    results = [_poll(proxy, lower) for _ in range(E3DCProxy.ENERGY_DROP_TOLERANCE)]
    assert all(result == [None] * 3 for result in results[:-1])
    assert results[-1] == list(lower)
