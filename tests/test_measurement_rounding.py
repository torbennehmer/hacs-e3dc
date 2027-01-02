"""Tests for dropping float32 noise from RSCP measurements (#412)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from e3dc._rscpTags import PowermeterType, RscpTag
from homeassistant.components.sensor import SensorStateClass
import pytest

from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

METER = "additional-consumption-4"
PHASES = ("L1", "L2", "L3")

# Readings as reported in #412.
VOLTAGE = 229.300003051758
CURRENT = 2.00999999046326
FREQUENCY = 49.9949989318848
TEMPERATURE = 37.9000015258789


def _pvi_response(*values: tuple[RscpTag, Any]) -> tuple[str, str, list[Any]]:
    """Build a decoded PVI_DATA response with one PVI_VALUE container per tag."""
    return (
        "PVI_DATA",
        "Container",
        [
            (tag.name, "Container", [("PVI_VALUE", "Float32", value)])
            for tag, value in values
        ],
    )


def _make_proxy() -> E3DCProxy:
    """Build a proxy without a connection."""
    proxy = E3DCProxy.__new__(E3DCProxy)
    proxy._energy_last = {}
    proxy._energy_drops = {}
    proxy._energy_zero_polls = {}
    proxy.e3dc = MagicMock()
    return proxy


def test_inverter_phase_voltage_and_current_are_rounded() -> None:
    """AC voltage and current lose the noise, power is passed on unchanged."""
    proxy = _make_proxy()
    proxy.e3dc.sendRequest.return_value = _pvi_response(
        (RscpTag.PVI_AC_POWER, 460.75),
        (RscpTag.PVI_AC_VOLTAGE, VOLTAGE),
        (RscpTag.PVI_AC_CURRENT, CURRENT),
    )
    # Exact comparison on purpose: approx() would hide the noise.
    assert proxy._pvi_phase_metrics(0) == {
        "power": 460.75,
        "voltage": 229.3,
        "current": 2.01,
    }


def test_inverter_frequency_and_temperature_are_rounded() -> None:
    """Frequency keeps two digits, temperatures keep one."""
    proxy = _make_proxy()
    aux = _pvi_response((RscpTag.PVI_AC_FREQUENCY, FREQUENCY))
    aux[2].append(("PVI_TEMPERATURE_COUNT", "Uint32", 1))
    proxy.e3dc.sendRequest.side_effect = [
        aux,
        _pvi_response((RscpTag.PVI_TEMPERATURE, TEMPERATURE)),
    ]
    result = proxy._pvi_aux_metrics()
    assert result["pvi-frequency"] == 49.99
    assert result["pvi-temperature-1"] == 37.9


def test_missing_inverter_values_stay_unknown() -> None:
    """Values the inverter does not report are None."""
    proxy = _make_proxy()
    proxy.e3dc.sendRequest.return_value = _pvi_response()
    assert proxy._pvi_phase_metrics(0) == {
        "power": None,
        "voltage": None,
        "current": None,
    }


@pytest.mark.parametrize(("raw", "expected"), [(VOLTAGE, 229.3), (None, None)])
def test_powermeter_voltages_are_rounded(
    raw: float | None, expected: float | None
) -> None:
    """Grid and additional powermeter voltages lose the noise."""
    proxy = _make_proxy()
    meters = [
        (0, PowermeterType.PM_TYPE_ROOT.value, "root-pm"),
        (4, PowermeterType.PM_TYPE_ADDITIONAL_CONSUMPTION.value, METER),
    ]
    proxy.e3dc_config = {
        "powermeters": [
            {
                "index": index,
                "type": pm_type,
                "key": key,
                "negate-measure": False,
                "total-state-class": SensorStateClass.TOTAL,
            }
            for index, pm_type, key in meters
        ]
    }
    proxy.e3dc.get_powermeters_data.return_value = [
        {
            "index": index,
            "type": pm_type,
            "power": dict.fromkeys(PHASES, 100.0),
            "energy": dict.fromkeys(PHASES, 1000.0),
            "voltage": dict.fromkeys(PHASES, raw),
        }
        for index, pm_type, _ in meters
    ]
    proxy._pvi_phase_metrics = lambda index: {
        "power": None,
        "voltage": None,
        "current": None,
    }
    proxy._pvi_aux_metrics = dict

    result = proxy.get_powermeters_data()

    for phase in ("l1", "l2", "l3"):
        assert result[f"grid-voltage-{phase}"] == expected
        assert result[f"{METER}-voltage-{phase}"] == expected
