"""Tests for capability probing, retries and value validation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import coordinator as coordinator_module
from custom_components.e3dc_rscp.coordinator import _capability_value_valid
from custom_components.e3dc_rscp.e3dc_proxy import E3DCFeatureUnsupportedError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, True),
        (0, True),
        (1, True),
        (42.5, True),
        (-10, True),
        (float("inf"), False),
        (float("-inf"), False),
        (float("nan"), False),
        (2.8e-43, False),
        (None, False),
        ("", False),
        ("   ", False),
        ("IDLE", True),
        ({}, False),
        ({"a": 1}, True),
        ({"a": 2.8e-43}, False),
        ({"a": None, "b": 5}, True),
        (None, False),
    ],
)
def test_value_validation(value, expected):
    """Placeholder, invalid and real values are classified correctly."""
    assert _capability_value_valid(value) is expected


def _supported_system_probes(coordinator):
    proxy = coordinator.proxy
    proxy.get_fs_usage.return_value = {"fs_use_percent": 32, "fs_size": 100}
    proxy.get_network_info.return_value = {"ip_address": "192.168.1.10"}
    proxy.get_server_online_status.return_value = {"server_online": True}
    proxy.get_update_status.return_value = 0


@pytest.mark.asyncio
async def test_supported_probes_are_cached(coordinator):
    """Supported probes are cached as True."""
    _supported_system_probes(coordinator)

    await coordinator._async_detect_capabilities()

    assert coordinator.capabilities["sys_fs_usage"] is True
    assert coordinator.capabilities["sys_network"] is True
    assert coordinator.capabilities["sys_server"] is True
    assert coordinator.capabilities["sys_update"] is True
    assert coordinator.has_capability("sys_network") is True


@pytest.mark.asyncio
async def test_unsupported_probe_is_definitive(coordinator):
    """A definitive unsupported answer is cached as False without retries."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = E3DCFeatureUnsupportedError(
        "Feature not supported by E3DC"
    )

    await coordinator._async_detect_capabilities()

    assert coordinator.capabilities["sys_fs_usage"] is False
    assert "sys_fs_usage" not in coordinator._pending_capability_probes


@pytest.mark.asyncio
async def test_transient_probe_retries_are_capped_without_reload(
    coordinator, monkeypatch
):
    """Transient failures are retried a bounded number of times, never reloading."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = HomeAssistantError(
        "Communication Failure: Failed to send data"
    )
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator._async_detect_capabilities()
    assert coordinator.capabilities["sys_fs_usage"] is None
    assert coordinator.proxy.get_fs_usage.call_count == 1

    for _ in range(coordinator_module._MAX_CAPABILITY_RETRIES + 2):
        coordinator._capability_retry_ready_at = 0
        await coordinator._async_retry_unknown_capabilities()

    assert coordinator.proxy.get_fs_usage.call_count == (
        1 + coordinator_module._MAX_CAPABILITY_RETRIES
    )
    assert "sys_fs_usage" not in coordinator._pending_capability_probes
    reload.assert_not_called()


@pytest.mark.asyncio
async def test_late_resolved_probe_does_not_reload(coordinator):
    """A probe resolving later does not trigger a full entry reload."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = [
        HomeAssistantError("transient"),
        {"fs_use_percent": 12},
    ]
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator._async_detect_capabilities()
    coordinator._capability_retry_ready_at = 0
    await coordinator._async_retry_unknown_capabilities()

    assert coordinator.capabilities["sys_fs_usage"] is True
    reload.assert_not_called()


@pytest.mark.asyncio
async def test_static_network_info_reuses_probe_result(coordinator):
    """Network information is read once and reused after the probe."""
    _supported_system_probes(coordinator)
    await coordinator._async_detect_capabilities()

    await coordinator._load_static_system_info()

    assert coordinator._mydata["sys-ip-address"] == "192.168.1.10"
    assert coordinator.proxy.get_network_info.call_count == 1


@pytest.mark.asyncio
async def test_system_loaders_skip_unsupported_capabilities(coordinator):
    """Unsupported system features do not issue RSCP polling requests."""
    coordinator._capabilities.update(
        {"sys_server": False, "sys_fs_usage": False, "sys_update": False}
    )
    await coordinator._load_and_process_system_info_extended(
        include_server=True, include_slow=True
    )
    coordinator.proxy.get_server_online_status.assert_not_called()
    coordinator.proxy.get_fs_usage.assert_not_called()
    coordinator.proxy.get_update_status.assert_not_called()


@pytest.mark.asyncio
async def test_multiple_battery_and_dcdc_indices(coordinator):
    """Every discovered battery and DCDC index is probed and polled."""
    _supported_system_probes(coordinator)
    proxy = coordinator.proxy
    proxy.get_batteries.return_value = [{"index": 0}, {"index": 2}]
    proxy.get_battery_cell_voltage_range.side_effect = lambda idx, **kwargs: {
        "max_cell_voltage": 3.6 + idx * 0.1,
        "min_cell_voltage": 3.4 + idx * 0.1,
    }
    proxy.get_battery_internals.return_value = {"bpm_status": 1}
    proxy.get_dcdc_count.return_value = 2
    proxy.get_dcdc_data.side_effect = lambda idx, **kwargs: {
        "state": "RUN" if idx == 1 else "IDLE",
        "u_bat": 50 + idx,
    }

    await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == [0, 2]
    assert coordinator.dcdc_indices == [0, 1]
    assert coordinator.has_capability("battery_cells:0")
    assert coordinator.has_capability("battery_cells:2")
    assert coordinator.has_capability("battery_bpm:2")
    assert coordinator.has_capability("dcdc:0")
    assert coordinator.has_capability("dcdc:1")
    proxy.get_battery_cell_voltage_range.assert_any_call(0, retries=0)
    proxy.get_battery_cell_voltage_range.assert_any_call(2, retries=0)
    proxy.get_dcdc_data.assert_any_call(1, retries=0)

    await coordinator._load_and_process_battery_extended(
        include_cells=True, include_bpm=True
    )
    await coordinator._load_and_process_dcdc_data()
    assert coordinator._mydata["bat-0-max-cell-voltage"] == 3.6
    assert coordinator._mydata["bat-2-min-cell-voltage"] == 3.6
    assert coordinator._mydata["bat-2-bpm-status"] == 1
    assert coordinator._mydata["dcdc-1-state"] == "RUN"
    proxy.get_dcdc_data.assert_any_call(1)
    proxy.get_battery_cell_voltage_range.assert_any_call(2)


@pytest.mark.asyncio
async def test_battery_and_dcdc_loaders_skip_without_capability(coordinator):
    """Unsupported per-index capabilities skip polling entirely."""
    coordinator._battery_indices = [0]
    coordinator._dcdc_indices = [0]
    coordinator._capabilities.update(
        {"battery_cells:0": False, "battery_bpm:0": False, "dcdc:0": False}
    )
    await coordinator._load_and_process_battery_extended(
        include_cells=True, include_bpm=True
    )
    await coordinator._load_and_process_dcdc_data()
    coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()
    coordinator.proxy.get_battery_internals.assert_not_called()
    coordinator.proxy.get_dcdc_data.assert_not_called()


@pytest.mark.asyncio
async def test_multiple_pvi_indices_are_probed_and_polled(coordinator):
    """Every discovered PVI is probed and receives its own data keys."""
    _supported_system_probes(coordinator)
    coordinator.proxy.e3dc_config = {"pvis": [{"index": 0}, {"index": 3}]}
    coordinator.proxy.get_pvi_on_grid.side_effect = lambda idx, **kwargs: {
        "on_grid": True,
        "last_error": "3 [00000000]",
    }
    coordinator.proxy.get_pvi_apparent_reactive_power.side_effect = (
        lambda idx, **kwargs: {
            "apparent-l1": 100.0 + idx,
            "reactive-l1": 10.0 + idx,
        }
    )
    coordinator.proxy.get_pvi_ac_energy_all.side_effect = lambda idx, **kwargs: {
        "energy-l1": 1000.0 + idx
    }

    await coordinator._async_detect_capabilities()

    assert coordinator.pvi_indices == [0, 3]
    assert coordinator.has_capability("pvi_extended:0")
    assert coordinator.has_capability("pvi_extended:3")
    coordinator.proxy.get_pvi_on_grid.assert_any_call(3, retries=0)

    await coordinator._load_and_process_pvi_extended(
        include_power=True, include_energy=True
    )
    assert coordinator._mydata["pvi-3-on-grid"] is True
    assert coordinator._mydata["pvi-3-last-error"] == "ok"
    assert coordinator._mydata["pvi-3-apparent-l1"] == 103.0
    assert coordinator._mydata["pvi-3-ac-energy-l1"] == 1003.0
    assert coordinator._mydata["pvi-0-last-error-attributes"]["error_active"] is False


@pytest.mark.asyncio
async def test_pvi_extended_skipped_on_farm_controller(coordinator):
    """Farm controllers do not poll PVI extended data."""
    coordinator._isFarmController = True
    coordinator._pvi_indices = [0]
    coordinator._capabilities["pvi_extended:0"] = True
    await coordinator._load_and_process_pvi_extended(
        include_power=True, include_energy=True
    )
    coordinator.proxy.get_pvi_on_grid.assert_not_called()


@pytest.mark.asyncio
async def test_ems_loaders_skip_unsupported_and_load_supported(coordinator):
    """EMS loaders are gated per capability and use kebab-case data keys."""
    coordinator._capabilities.update(
        {
            "ems_remaining": False,
            "ems_limits": False,
            "generator": False,
            "ep_reserve": False,
            "peak_shaving": False,
            "max_fuse_power": False,
            "connected_power": False,
            "ep_delay": False,
        }
    )
    await coordinator._load_and_process_remaining_battery_power()
    await coordinator._load_and_process_ems_limits()
    await coordinator._load_and_process_generator_state()
    await coordinator._load_and_process_ems_extended()
    coordinator.proxy.get_remaining_battery_power.assert_not_called()
    coordinator.proxy.get_used_charge_discharge_limits.assert_not_called()
    coordinator.proxy.get_generator_state.assert_not_called()
    coordinator.proxy.get_ep_reserve.assert_not_called()

    coordinator._capabilities.update(
        {
            "ems_remaining": True,
            "ems_limits": True,
            "generator": True,
            "ep_reserve": True,
            "peak_shaving": True,
            "max_fuse_power": True,
            "connected_power": True,
            "ep_delay": True,
        }
    )
    coordinator.proxy.get_remaining_battery_power.return_value = {
        "remaining-charge-power": 3000,
        "remaining-discharge-power": 2500,
    }
    coordinator.proxy.get_used_charge_discharge_limits.return_value = {
        "used-charge-limit": 1000,
        "used-discharge-limit": 900,
    }
    coordinator.proxy.get_generator_state.return_value = {"generator_state": 1}
    coordinator.proxy.get_ep_reserve.return_value = 50
    coordinator.proxy.get_peak_shaving_power.return_value = 5000
    coordinator.proxy.get_ep_delay.return_value = 10
    coordinator.proxy.get_max_fuse_power.return_value = 24150
    coordinator.proxy.get_connected_power.return_value = 7560

    await coordinator._load_and_process_remaining_battery_power()
    await coordinator._load_and_process_ems_limits()
    await coordinator._load_and_process_generator_state()
    await coordinator._load_and_process_ems_extended()

    assert coordinator._mydata["ems-remaining-charge-power"] == 3000
    assert coordinator._mydata["ems-used-charge-limit"] == 1000
    assert coordinator._mydata["ems-generator-state"] is True
    assert coordinator._mydata["ems-ep-reserve"] == 50
    assert coordinator._mydata["ems-connected-power"] == 7560


@pytest.mark.asyncio
async def test_wallbox_capabilities_are_per_wallbox(coordinator):
    """Each wallbox gets its own capability flags."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0"},
        {"index": 1, "key": "wb1"},
    ]
    coordinator.proxy.get_wallbox_diagnostics.side_effect = lambda idx, **kwargs: (
        {"diag_errors": 0, "diag_warnings": 0, "diag_temp_1": 30.0}
        if idx == 0
        else (_ for _ in ()).throw(
            E3DCFeatureUnsupportedError("Feature not supported by E3DC")
        )
    )
    coordinator.proxy.get_wallbox_phase_data.side_effect = lambda idx, **kwargs: (
        {"power_l1": 100.0, "energy_l1": 1.2345}
        if idx == 1
        else (_ for _ in ()).throw(
            E3DCFeatureUnsupportedError("Feature not supported by E3DC")
        )
    )

    await coordinator.async_detect_wallbox_capabilities()

    assert coordinator.has_wallbox_capability(0, "wallbox_diag") is True
    assert coordinator.has_wallbox_capability(0, "wallbox_phases") is False
    assert coordinator.has_wallbox_capability(1, "wallbox_diag") is False
    assert coordinator.has_wallbox_capability(1, "wallbox_phases") is True


@pytest.mark.asyncio
async def test_wallbox_optional_polling_only_when_due(coordinator):
    """Optional wallbox data is only requested on medium polls."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {
        0: {"wallbox_diag": True, "wallbox_phases": True}
    }
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.proxy.get_wallbox_data.return_value = {}
    coordinator.proxy.get_wallbox_ems_settings.return_value = {
        "battery-before-car-mode": False,
        "battery-to-car-mode": False,
        "battery-wallbox-discharge-limit": 0,
        "wallbox-enforce-power-assignment": False,
    }
    coordinator.proxy.get_wallbox_diagnostics.return_value = {
        "diag_errors": 0,
        "diag_warnings": 0,
        "diag_temp_1": 30.0,
        "diag_temp_2": 31.0,
    }
    coordinator.proxy.get_wallbox_phase_data.return_value = {
        "power_l1": 100.0,
        "energy_l1": 1.234,
        "active_phases": 7,
    }

    await coordinator._load_and_process_wallbox_data(include_optional=False)
    coordinator.proxy.get_wallbox_diagnostics.assert_not_called()
    coordinator.proxy.get_wallbox_phase_data.assert_not_called()

    await coordinator._load_and_process_wallbox_data(include_optional=True)
    assert coordinator._mydata["wb0-diag-temp-1"] == 30.0
    assert coordinator._mydata["wb0-power-l1"] == 100.0
    assert coordinator._mydata["wb0-energy-l1"] == 1.234
    assert coordinator._mydata["wb0-active-phases"] == 7


def test_wallbox_energy_rounding_preserves_precision():
    """Wallbox energy values keep three decimal places."""
    from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

    assert E3DCProxy._round_or_none(1.23456, 3) == 1.235
    assert E3DCProxy._round_or_none(123.4, 0) == 123.0
    assert E3DCProxy._round_or_none(True, 3) is None
    assert E3DCProxy._round_or_none(None, 3) is None


@pytest.mark.asyncio
async def test_wallbox_probe_retries_are_capped(coordinator, monkeypatch):
    """Transient wallbox probe failures are retried a bounded number of times."""
    _supported_system_probes(coordinator)
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator.proxy.get_wallbox_diagnostics.side_effect = HomeAssistantError(
        "transient"
    )
    coordinator.proxy.get_wallbox_phase_data.side_effect = E3DCFeatureUnsupportedError(
        "unsupported"
    )
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator.async_detect_wallbox_capabilities()
    assert coordinator._pending_wallbox_probes
    for _ in range(coordinator_module._MAX_CAPABILITY_RETRIES + 2):
        coordinator._capability_retry_ready_at = 0
        await coordinator._async_retry_unknown_capabilities()

    assert not coordinator._pending_wallbox_probes
    assert coordinator.proxy.get_wallbox_diagnostics.call_count == (
        1 + coordinator_module._MAX_CAPABILITY_RETRIES
    )
    reload.assert_not_called()
