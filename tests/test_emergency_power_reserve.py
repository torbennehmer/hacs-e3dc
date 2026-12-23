"""Tests for reading and setting the emergency power reserve."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag, RscpType
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp.const import DOMAIN
from custom_components.e3dc_rscp.e3dc_proxy import (
    E3DCFeatureUnsupportedError,
    E3DCProxy,
)
from custom_components.e3dc_rscp.number import (
    _FALLBACK_MAX_EMERGENCY_POWER_RESERVE_WH,
    async_setup_entry,
)

RESERVE = {"energy": 5907.0, "max-energy": 11813.51}


def _container(*params):
    """Build a decoded SE_EP_RESERVE answer, pye3dc returns names as strings."""
    return (
        RscpTag.SE_EP_RESERVE.name,
        RscpType.Container.name,
        [(tag.name, rscp_type.name, value) for tag, rscp_type, value in params],
    )


# Answers of an S10E Pro (P10_2026_027).
READ_ANSWER = _container(
    (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 0),
    (RscpTag.SE_PARAM_EP_RESERVE, RscpType.Float32, 50.0021),
    (RscpTag.SE_PARAM_EP_RESERVE_W, RscpType.Float32, 5907.0),
    (RscpTag.SE_PARAM_EP_RESERVE_MAX_W, RscpType.Float32, 11813.51),
)
WRITE_ANSWER = _container(
    (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 0),
    (RscpTag.SE_PARAM_EP_RESERVE, RscpType.Float32, 49.0964),
    (RscpTag.SE_PARAM_EP_RESERVE_W, RscpType.Float32, 5800.0),
)
REJECTED_ANSWER = _container(
    (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 4294967295),
    (RscpTag.SE_PARAM_INT, RscpType.Int32, -1),
)


def _proxy(answer) -> E3DCProxy:
    proxy = object.__new__(E3DCProxy)
    proxy.e3dc = MagicMock()
    proxy.e3dc.sendRequest.return_value = answer
    return proxy


async def _reserve_entity(hass, coordinator):
    """Set up the number platform and return the reserve entity, if any."""
    hass.data[DOMAIN] = {coordinator.config_entry.unique_id: coordinator}
    entities = []
    await async_setup_entry(hass, coordinator.config_entry, entities.extend)
    return next(
        (e for e in entities if e.entity_description.key == "emergency-power-reserve"),
        None,
    )


def test_proxy_reads_reserve_in_wh():
    """The reserve and its maximum are returned in Wh, not in percent."""
    assert _proxy(READ_ANSWER).get_emergency_power_reserve() == RESERVE


def test_proxy_write_sends_wh_and_returns_new_reserve():
    """A write sends index and Wh; its answer carries no maximum."""
    proxy = _proxy(WRITE_ANSWER)

    result = proxy.set_emergency_power_reserve(5800)

    assert result == {"energy": 5800.0, "max-energy": None}
    assert proxy.e3dc.sendRequest.call_args.args[0] == (
        RscpTag.SE_REQ_SET_EP_RESERVE,
        RscpType.Container,
        [
            (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 0),
            (RscpTag.SE_PARAM_EP_RESERVE_W, RscpType.Float32, 5800.0),
        ],
    )


def test_proxy_rejected_write_raises():
    """An answer without a reserve means the E3DC rejected the write."""
    with pytest.raises(HomeAssistantError, match="Failed to set"):
        _proxy(REJECTED_ANSWER).set_emergency_power_reserve(5800)


async def test_write_keeps_known_maximum(coordinator):
    """A successful write updates the reserve and keeps the maximum."""
    coordinator._process_emergency_power_reserve(RESERVE)
    coordinator.proxy.set_emergency_power_reserve.return_value = {
        "energy": 5800.0,
        "max-energy": None,
    }

    await coordinator.async_set_emergency_power_reserve(5800)

    assert coordinator._mydata["emergency-power-reserve"] == 5800.0
    assert coordinator._mydata["emergency-power-reserve-max"] == 11813.51


async def test_rejected_write_keeps_reserve_and_polling(coordinator):
    """A rejected write surfaces, keeps the old value and releases the guard."""
    coordinator._process_emergency_power_reserve(RESERVE)
    coordinator.proxy.set_emergency_power_reserve.side_effect = HomeAssistantError(
        "Failed to set emergency power reserve"
    )

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_emergency_power_reserve(5800)

    assert coordinator._mydata["emergency-power-reserve"] == 5907.0
    assert coordinator._update_guard_emergency_power_reserve is False


async def test_probe_creates_entity_with_reported_maximum(hass, coordinator):
    """The probe result alone is enough to set up the entity."""
    coordinator.proxy.get_emergency_power_reserve.return_value = RESERVE

    await coordinator._async_detect_capabilities()
    entity = await _reserve_entity(hass, coordinator)

    coordinator.proxy.get_emergency_power_reserve.assert_called_once_with(retries=0)
    assert entity.native_value == 5907.0
    assert entity.native_max_value == 11813


@pytest.mark.parametrize(
    "probe",
    [
        {"side_effect": E3DCFeatureUnsupportedError("not supported")},
        {"return_value": {"energy": None, "max-energy": None}},
    ],
)
async def test_unsupported_unit_gets_no_entity(hass, coordinator, probe):
    """Units without a reserve get no entity and are not probed again."""
    coordinator.proxy.get_emergency_power_reserve.configure_mock(**probe)

    await coordinator._async_detect_capabilities()

    assert coordinator.capabilities["emergency_power_reserve"] is False
    assert "emergency_power_reserve" not in coordinator._pending_capability_probes
    assert await _reserve_entity(hass, coordinator) is None


async def test_failed_probe_is_retried(coordinator):
    """A request that fails at startup is retried later."""
    coordinator.proxy.get_emergency_power_reserve.side_effect = [
        HomeAssistantError("transient"),
        RESERVE,
    ]

    await coordinator._async_detect_capabilities()
    assert coordinator.capabilities["emergency_power_reserve"] is None

    coordinator._capability_retry_ready_at = 0
    await coordinator._async_retry_unknown_capabilities()

    assert coordinator.has_capability("emergency_power_reserve") is True
    assert coordinator._mydata["emergency-power-reserve"] == 5907.0


@pytest.mark.parametrize(
    ("capacity", "expected"),
    [
        (26100, 26100),
        (0, _FALLBACK_MAX_EMERGENCY_POWER_RESERVE_WH),
        (33, _FALLBACK_MAX_EMERGENCY_POWER_RESERVE_WH),  # Ah instead of Wh
        (None, _FALLBACK_MAX_EMERGENCY_POWER_RESERVE_WH),
    ],
)
@pytest.mark.parametrize("reported_max", [None, 0.0])
async def test_missing_maximum(hass, coordinator, reported_max, capacity, expected):
    """Without a maximum, only a plausible installed capacity is the limit."""
    coordinator._capabilities["emergency_power_reserve"] = True
    coordinator._mydata["system-battery-installed-capacity"] = capacity
    coordinator._process_emergency_power_reserve(
        {"energy": 5907.0, "max-energy": reported_max}
    )

    entity = await _reserve_entity(hass, coordinator)

    assert entity.native_max_value == expected


async def test_reserve_is_polled_once_per_minute(coordinator, monkeypatch):
    """The reserve is not read on every coordinator update."""
    now = 1000.0
    monkeypatch.setattr("custom_components.e3dc_rscp.coordinator.time", lambda: now)
    for name in dir(coordinator):
        if name.startswith("_load_and_process_") and "reserve" not in name:
            monkeypatch.setattr(coordinator, name, _noop)
    coordinator._capabilities["emergency_power_reserve"] = True
    read = coordinator.proxy.get_emergency_power_reserve
    read.return_value = RESERVE

    await coordinator._async_update_data()
    now += 50
    await coordinator._async_update_data()
    assert read.call_count == 1

    now += 10
    await coordinator._async_update_data()
    assert read.call_count == 2


async def _noop(*args, **kwargs) -> None:
    """Replace the loaders that are not under test."""
