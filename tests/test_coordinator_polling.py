"""Tests for polling intervals of added monitoring values."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers import entity_registry as er


def _enable_entities(hass, coordinator, keys):
    ent_reg = er.async_get(hass)
    for key in keys:
        ent_reg.async_get_or_create(
            domain=("binary_sensor" if key == "ems-generator-state" else "sensor"),
            platform="e3dc_rscp",
            unique_id=f"{coordinator.uid}_{key}",
            config_entry=coordinator.config_entry,
        )


async def _noop_loaders(monkeypatch, coordinator):
    for name in (
        "_load_and_process_poll",
        "_load_and_process_system_status",
        "_load_and_process_emergency_power_status",
        "_load_and_process_power_settings",
        "_load_and_process_manual_charge",
        "_load_and_process_sgready_state",
        "_load_and_process_powermeters_data",
        "_load_and_process_pvi_strings_data",
        "_load_and_process_wallbox_data",
        "_load_and_process_db_data_today",
        "_load_and_process_db_data_timespan",
    ):
        monkeypatch.setattr(coordinator, name, AsyncMock())
    coordinator._next_stat_update = 10**12


@pytest.mark.asyncio
async def test_update_data_respects_medium_and_slow_intervals(
    monkeypatch, coordinator, hass
):
    """Medium values poll every 60s, slow values every 300s."""
    await _noop_loaders(monkeypatch, coordinator)
    _enable_entities(
        hass,
        coordinator,
        (
            "sys-fs-use-percent",
            "sys-update-status",
            "ems-remaining-charge-power",
            "ems-used-charge-limit",
            "ems-generator-state",
            "ems-ep-reserve",
        ),
    )
    coordinator._capabilities.update(
        {
            "sys_fs_usage": True,
            "sys_update": True,
            "sys_server": False,
            "ems_remaining": True,
            "ems_limits": True,
            "generator": True,
            "ep_reserve": True,
            "peak_shaving": False,
            "max_fuse_power": False,
            "connected_power": False,
            "ep_delay": False,
        }
    )
    coordinator._pending_capability_probes = {}
    coordinator._pending_wallbox_probes = {}
    coordinator.proxy.get_fs_usage.return_value = {"fs_use_percent": 32}
    coordinator.proxy.get_update_status.return_value = 0
    coordinator.proxy.get_remaining_battery_power.return_value = {
        "remaining-charge-power": 100,
        "remaining-discharge-power": 90,
    }
    coordinator.proxy.get_used_charge_discharge_limits.return_value = {
        "used-charge-limit": 50
    }
    coordinator.proxy.get_generator_state.return_value = {"generator_state": 0}
    coordinator.proxy.get_ep_reserve.return_value = 50

    await coordinator._async_update_data()
    assert coordinator.proxy.get_fs_usage.call_count == 1
    assert coordinator.proxy.get_ep_reserve.call_count == 1
    assert coordinator.proxy.get_remaining_battery_power.call_count == 1
    assert coordinator._next_medium_update > 0
    assert coordinator._next_slow_update > 0

    await coordinator._async_update_data()
    assert coordinator.proxy.get_fs_usage.call_count == 1
    assert coordinator.proxy.get_ep_reserve.call_count == 1
    assert coordinator.proxy.get_remaining_battery_power.call_count == 1

    coordinator._next_medium_update = 0
    await coordinator._async_update_data()
    assert coordinator.proxy.get_remaining_battery_power.call_count == 2
    assert coordinator.proxy.get_fs_usage.call_count == 1

    coordinator._next_slow_update = 0
    await coordinator._async_update_data()
    assert coordinator.proxy.get_fs_usage.call_count == 2
    assert coordinator.proxy.get_ep_reserve.call_count == 2
