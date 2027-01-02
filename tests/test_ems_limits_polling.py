"""Tests for the polling interval of the used charge and discharge limits."""

from __future__ import annotations

from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp.const import DOMAIN

KEY = "ems-used-charge-limit"


async def _noop(*args, **kwargs) -> None:
    """Replace the loaders that are not under test."""


async def test_used_limits_are_polled_every_minute(hass, coordinator, monkeypatch):
    """Used limits follow the 60 second interval and update the sensor data."""
    for name in dir(coordinator):
        if name.startswith("_load_and_process_") and "ems_limits" not in name:
            monkeypatch.setattr(coordinator, name, _noop)
    now = 1000.0
    monkeypatch.setattr("custom_components.e3dc_rscp.coordinator.time", lambda: now)
    coordinator._capabilities["ems_limits"] = True
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{coordinator.uid}_{KEY}",
        config_entry=coordinator.config_entry,
    )
    get_limits = coordinator.proxy.get_used_charge_discharge_limits
    get_limits.return_value = {
        "used-charge-limit": 9000,
        "used-discharge-limit": -9000,
    }

    await coordinator._async_update_data()
    now += 50
    await coordinator._async_update_data()
    assert get_limits.call_count == 1

    get_limits.return_value = {
        "used-charge-limit": 2100,
        "used-discharge-limit": -9000,
    }
    now += 10
    await coordinator._async_update_data()
    assert get_limits.call_count == 2
    assert coordinator._mydata[KEY] == 2100
