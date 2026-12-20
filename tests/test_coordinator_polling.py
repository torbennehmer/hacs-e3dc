"""Tests for polling behaviour, gating and refresh intervals."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp.coordinator import (
    _MEDIUM_REFRESH_INTERVAL,
    _SLOW_REFRESH_INTERVAL,
)


async def _patch_existing_loaders(monkeypatch, coordinator):
    """Replace all pre-existing poll loaders with no-ops."""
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


class TestLoaderGating:
    """Unsupported features must skip their RSCP requests entirely."""

    @pytest.mark.asyncio
    async def test_dcdc_skipped_without_capability(self, coordinator):
        coordinator._capabilities["dcdc"] = False
        await coordinator._load_and_process_dcdc_data()
        coordinator.proxy.get_dcdc_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_pvi_skipped_without_capability(self, coordinator):
        coordinator._capabilities["pvi_extended"] = False
        await coordinator._load_and_process_pvi_extended(
            include_power=True, include_energy=True
        )
        coordinator.proxy.get_pvi_on_grid.assert_not_called()
        coordinator.proxy.get_pvi_apparent_reactive_power.assert_not_called()
        coordinator.proxy.get_pvi_ac_energy_all.assert_not_called()

    @pytest.mark.asyncio
    async def test_pvi_skipped_on_farm_controller(self, coordinator):
        coordinator._capabilities["pvi_extended"] = True
        coordinator._isFarmController = True
        await coordinator._load_and_process_pvi_extended(
            include_power=True, include_energy=True
        )
        coordinator.proxy.get_pvi_on_grid.assert_not_called()

    @pytest.mark.asyncio
    async def test_system_info_respects_capabilities(self, coordinator):
        coordinator._capabilities.update(
            {
                "sys_server": False,
                "sys_fs_usage": False,
                "sys_update": False,
            }
        )
        await coordinator._load_and_process_system_info_extended(
            include_server=True, include_slow=True
        )
        coordinator.proxy.get_server_online_status.assert_not_called()
        coordinator.proxy.get_fs_usage.assert_not_called()
        coordinator.proxy.get_update_status.assert_not_called()
        coordinator.proxy.get_network_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_battery_loaders_respect_capabilities(self, coordinator):
        coordinator._capabilities.update({"battery_cells": False, "battery_bpm": False})
        await coordinator._load_and_process_battery_extended(
            include_cells=True, include_bpm=True
        )
        coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()
        coordinator.proxy.get_battery_internals.assert_not_called()

    @pytest.mark.asyncio
    async def test_ems_loaders_respect_capabilities(self, coordinator):
        for name in (
            "ems_remaining",
            "ems_limits",
            "generator",
            "ep_reserve",
            "peak_shaving",
            "ep_delay",
            "max_fuse_power",
            "connected_power",
        ):
            coordinator._capabilities[name] = False
        await coordinator._load_and_process_remaining_battery_power()
        await coordinator._load_and_process_ems_limits()
        await coordinator._load_and_process_generator_state()
        await coordinator._load_and_process_ems_extended()
        coordinator.proxy.get_remaining_battery_power.assert_not_called()
        coordinator.proxy.get_used_charge_discharge_limits.assert_not_called()
        coordinator.proxy.get_generator_state.assert_not_called()
        coordinator.proxy.get_ep_reserve.assert_not_called()
        coordinator.proxy.get_peak_shaving_power.assert_not_called()
        coordinator.proxy.get_ep_delay.assert_not_called()
        coordinator.proxy.get_max_fuse_power.assert_not_called()
        coordinator.proxy.get_connected_power.assert_not_called()


class TestRefreshIntervals:
    """Static and slow values must not be polled on every cycle."""

    @pytest.mark.asyncio
    async def test_network_loaded_only_at_startup(self, coordinator):
        coordinator._capabilities["sys_network"] = True
        coordinator.proxy.get_network_info.return_value = {
            "ip_address": "192.168.1.10",
            "subnet_mask": "255.255.255.0",
            "gateway": "192.168.1.1",
            "dns": "192.168.1.1",
            "dhcp_status": True,
        }

        await coordinator._load_static_system_info()
        assert coordinator.data["sys-ip-address"] == "192.168.1.10"
        assert coordinator.proxy.get_network_info.call_count == 1

        # Polling loaders must never touch network info again.
        coordinator._capabilities["sys_server"] = False
        await coordinator._load_and_process_system_info_extended(
            include_server=True, include_slow=True
        )
        assert coordinator.proxy.get_network_info.call_count == 1

    @pytest.mark.asyncio
    async def test_system_info_slow_part_skipped(self, coordinator):
        coordinator._capabilities.update(
            {
                "sys_server": True,
                "sys_fs_usage": True,
                "sys_update": True,
            }
        )
        coordinator.proxy.get_server_online_status.return_value = {
            "server_online": True,
            "system_rebooting": False,
        }

        await coordinator._load_and_process_system_info_extended(
            include_server=True, include_slow=False
        )

        coordinator.proxy.get_server_online_status.assert_called_once()
        coordinator.proxy.get_fs_usage.assert_not_called()
        coordinator.proxy.get_update_status.assert_not_called()
        coordinator.proxy.get_network_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_system_info_server_skipped_on_fast_cycle(self, coordinator):
        coordinator._capabilities.update(
            {"sys_server": True, "sys_fs_usage": True, "sys_update": True}
        )
        coordinator.proxy.get_fs_usage.return_value = {"fs_use_percent": 32}
        coordinator.proxy.get_update_status.return_value = 0

        await coordinator._load_and_process_system_info_extended(
            include_server=False, include_slow=True
        )

        coordinator.proxy.get_server_online_status.assert_not_called()
        coordinator.proxy.get_fs_usage.assert_called_once()
        coordinator.proxy.get_update_status.assert_called_once()

    @pytest.mark.asyncio
    async def test_pvi_energy_only_on_slow_refresh(self, coordinator):
        coordinator._capabilities["pvi_extended"] = True
        coordinator.proxy.get_pvi_on_grid.return_value = {
            "on_grid": True,
            "last_error": "3 [00000000]",
        }
        coordinator.proxy.get_pvi_apparent_reactive_power.return_value = {
            "apparent_l1": 1.0
        }
        coordinator.proxy.get_pvi_ac_energy_all.return_value = {"energy_l1": 10.0}

        await coordinator._load_and_process_pvi_extended(
            include_power=True, include_energy=False
        )
        coordinator.proxy.get_pvi_ac_energy_all.assert_not_called()
        assert coordinator.data["pvi-last-error"] == "ok"

        await coordinator._load_and_process_pvi_extended(
            include_power=False, include_energy=True
        )
        coordinator.proxy.get_pvi_ac_energy_all.assert_called_once()
        assert coordinator.proxy.get_pvi_on_grid.call_count == 1
        assert coordinator.data["pvi-ac-energy_l1"] == 10.0

    @pytest.mark.asyncio
    async def test_battery_bpm_only_on_medium_refresh(self, coordinator):
        coordinator._capabilities.update({"battery_cells": True, "battery_bpm": True})
        coordinator.proxy.get_battery_cell_voltage_range.return_value = {
            "max_cell_voltage": 3.6,
            "min_cell_voltage": 3.5,
        }
        coordinator.proxy.get_battery_internals.return_value = {"bpm_status": 1}

        await coordinator._load_and_process_battery_extended(
            include_cells=True, include_bpm=False
        )
        coordinator.proxy.get_battery_internals.assert_not_called()
        assert coordinator.data["bat-max-cell-voltage"] == 3.6

        await coordinator._load_and_process_battery_extended(
            include_cells=False, include_bpm=True
        )
        coordinator.proxy.get_battery_internals.assert_called_once()
        assert coordinator.proxy.get_battery_cell_voltage_range.call_count == 1
        assert coordinator.data["bat-bpm-status"] == 1

    @pytest.mark.asyncio
    async def test_update_data_uses_intervals(self, monkeypatch, coordinator):
        await _patch_existing_loaders(monkeypatch, coordinator)
        coordinator._capabilities.update(
            {
                "ep_reserve": True,
                "sys_server": False,
                "sys_fs_usage": True,
                "sys_update": False,
                "ems_rem": False,
            }
        )
        coordinator.proxy.get_ep_reserve.return_value = 50
        coordinator.proxy.get_fs_usage.return_value = {"fs_use_percent": 32}

        await coordinator._async_update_data()
        assert coordinator.proxy.get_ep_reserve.call_count == 1
        assert coordinator.proxy.get_fs_usage.call_count == 1
        assert coordinator._next_slow_update > 0
        assert coordinator._next_medium_update > 0

        # Second poll within both intervals must skip slow/medium values.
        await coordinator._async_update_data()
        assert coordinator.proxy.get_ep_reserve.call_count == 1
        assert coordinator.proxy.get_fs_usage.call_count == 1

        # Force slow refresh due.
        coordinator._next_slow_update = 0
        await coordinator._async_update_data()
        assert coordinator.proxy.get_ep_reserve.call_count == 2
        assert coordinator.proxy.get_fs_usage.call_count == 2

        coordinator._next_medium_update = 0
        coordinator._next_slow_update = 10**12
        await coordinator._async_update_data()
        assert coordinator.proxy.get_ep_reserve.call_count == 2

    def test_interval_constants(self):
        assert _SLOW_REFRESH_INTERVAL > _MEDIUM_REFRESH_INTERVAL > 0


class TestWarningOnce:
    """Failing loaders log a warning only once and debug afterwards."""

    @pytest.mark.asyncio
    async def test_repeated_failure_logs_single_warning(self, coordinator, caplog):
        coordinator._capabilities["dcdc"] = True
        coordinator.proxy.get_dcdc_data.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )

        with caplog.at_level("DEBUG"):
            await coordinator._load_and_process_dcdc_data()
            await coordinator._load_and_process_dcdc_data()
            await coordinator._load_and_process_dcdc_data()

        warnings = [
            record for record in caplog.records if record.levelname == "WARNING"
        ]
        assert len(warnings) == 1
        assert "Failed to load DCDC data" in warnings[0].message

    @pytest.mark.asyncio
    async def test_wallbox_phase_loader_writes_data(self, coordinator):
        coordinator._wallbox_capabilities = {0: {"wallbox_phases": True}}
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.return_value = {
            "power_l1": 1,
            "power_l2": 3379,
            "power_l3": 3420,
            "energy_l1": 740,
            "active_phases": 7,
        }

        await coordinator._load_and_process_wallbox_data()

        assert coordinator.data["wb0-power-l1"] == 1
        assert coordinator.data["wb0-energy-l1"] == 740
        assert coordinator.data["wb0-active-phases"] == 7

    @pytest.mark.asyncio
    async def test_fast_poll_skips_added_monitoring_loaders(
        self, monkeypatch, coordinator
    ):
        """The default scan interval must not be loaded with diagnostics requests."""
        await _patch_existing_loaders(monkeypatch, coordinator)
        coordinator._capabilities.update(
            {
                "dcdc": True,
                "pvi_extended": True,
                "sys_server": True,
                "battery_cells": True,
                "battery_bpm": True,
                "ems_remaining": True,
                "generator": True,
            }
        )
        coordinator.proxy.get_dcdc_data.return_value = {"state": "IDLE"}
        coordinator.proxy.get_pvi_on_grid.return_value = {
            "on_grid": True,
            "last_error": "3 [00000000]",
        }
        coordinator.proxy.get_pvi_apparent_reactive_power.return_value = {}
        coordinator.proxy.get_server_online_status.return_value = {
            "server_online": True,
            "system_rebooting": False,
        }
        coordinator.proxy.get_battery_cell_voltage_range.return_value = {
            "max_cell_voltage": 3.6
        }
        coordinator.proxy.get_battery_internals.return_value = {"bpm_status": 1}
        coordinator.proxy.get_remaining_battery_power.return_value = {}
        coordinator.proxy.get_generator_state.return_value = {"generator_state": 0}
        coordinator._next_slow_update = 10**12
        coordinator._next_medium_update = 10**12

        await coordinator._async_update_data()

        coordinator.proxy.get_dcdc_data.assert_not_called()
        coordinator.proxy.get_pvi_on_grid.assert_not_called()
        coordinator.proxy.get_server_online_status.assert_not_called()
        coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()
        coordinator.proxy.get_battery_internals.assert_not_called()
        coordinator.proxy.get_remaining_battery_power.assert_not_called()
        coordinator.proxy.get_generator_state.assert_not_called()

        coordinator._next_medium_update = 0
        await coordinator._async_update_data()

        coordinator.proxy.get_dcdc_data.assert_called_once()
        coordinator.proxy.get_pvi_on_grid.assert_called_once()
        coordinator.proxy.get_server_online_status.assert_called_once()
        coordinator.proxy.get_battery_cell_voltage_range.assert_called_once()
        coordinator.proxy.get_battery_internals.assert_called_once()
        coordinator.proxy.get_remaining_battery_power.assert_called_once()
        coordinator.proxy.get_generator_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_wallbox_optional_data_skipped_on_fast_cycle(self, coordinator):
        coordinator._wallbox_capabilities = {
            0: {"wallbox_phases": True, "wallbox_diag": True}
        }
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_data.return_value = {}
        coordinator.proxy.get_wallbox_ems_settings.return_value = {
            "battery-before-car-mode": False,
            "battery-to-car-mode": False,
            "battery-wallbox-discharge-limit": 100,
            "wallbox-enforce-power-assignment": False,
        }

        await coordinator._load_and_process_wallbox_data(include_optional=False)

        coordinator.proxy.get_wallbox_data.assert_called_once()
        coordinator.proxy.get_wallbox_diagnostics.assert_not_called()
        coordinator.proxy.get_wallbox_phase_data.assert_not_called()
