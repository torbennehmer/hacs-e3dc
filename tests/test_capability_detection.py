"""Tests for capability probing and value validation."""

from __future__ import annotations

import importlib
import math
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp.const import DOMAIN
from custom_components.e3dc_rscp.coordinator import _capability_value_valid

integration_init = importlib.import_module("custom_components.e3dc_rscp")


class TestCapabilityValueValid:
    """Tests for _capability_value_valid."""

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
            ([], True),
        ],
    )
    def test_value_validation(self, value, expected):
        """Placeholder, invalid and real values are classified correctly."""
        assert _capability_value_valid(value) is expected


class TestCapabilityDetection:
    """Tests for coordinator capability detection."""

    @pytest.mark.asyncio
    async def test_all_probes_supported(self, coordinator):
        """Supported probes are cached as True."""
        proxy = coordinator.proxy
        proxy.get_dcdc_data.return_value = {"state": "IDLE"}
        proxy.get_pvi_on_grid.return_value = {
            "on_grid": True,
            "last_error": "3 [00000000]",
        }
        proxy.get_fs_usage.return_value = {"fs_use_percent": 32}
        proxy.get_network_info.return_value = {"ip_address": "192.168.1.10"}
        proxy.get_server_online_status.return_value = {"server_online": True}
        proxy.get_update_status.return_value = 0
        proxy.get_battery_cell_voltage_range.return_value = {"max_cell_voltage": 3.6}
        proxy.get_battery_internals.return_value = {"bpm_status": 1}
        proxy.get_remaining_battery_power.return_value = {
            "remaining_charge_power": 3000
        }
        proxy.get_used_charge_discharge_limits.return_value = {
            "used_charge_limit": 1000
        }
        proxy.get_generator_state.return_value = {"generator_state": 0}
        proxy.get_ep_reserve.return_value = 50
        proxy.get_peak_shaving_power.return_value = 5000
        proxy.get_ep_delay.return_value = 10
        proxy.get_max_fuse_power.return_value = 24150
        proxy.get_connected_power.return_value = 7560

        await coordinator._async_detect_capabilities()

        assert all(value is True for value in coordinator.capabilities.values())
        assert coordinator.has_capability("dcdc")
        assert coordinator.has_capability("pvi_extended")
        assert coordinator.has_capability("sys_network")
        assert "ep_overload" not in coordinator.capabilities

    @pytest.mark.asyncio
    async def test_unsupported_probe_cached_false(self, coordinator):
        """A definitive not-available response marks a capability unsupported."""
        coordinator.proxy.get_dcdc_data.side_effect = HomeAssistantError(
            "Communication Failure: E3DC not available"
        )
        coordinator.proxy.get_pvi_on_grid.return_value = {"on_grid": 2.8e-43}

        await coordinator._async_detect_capabilities()

        assert coordinator.capabilities["dcdc"] is False
        assert coordinator.capabilities["pvi_extended"] is False
        assert coordinator.has_capability("dcdc") is False

    @pytest.mark.asyncio
    async def test_generic_probe_error_not_marked_unsupported(
        self, coordinator, monkeypatch
    ):
        """Generic protocol/parsing errors stay unknown instead of unsupported."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator.proxy.get_dcdc_data.side_effect = HomeAssistantError(
            "Fatal error when talking to E3DC"
        )

        await coordinator._async_detect_capabilities()

        assert coordinator.capabilities["dcdc"] is None
        assert "dcdc" in coordinator._pending_capability_probes
        assert coordinator.proxy.get_dcdc_data.call_count == 3
        assert sleep.await_count == 2

    @pytest.mark.asyncio
    async def test_transient_probe_error_not_marked_unsupported(
        self, coordinator, caplog, monkeypatch
    ):
        """Timeouts/communication failures are not cached as unsupported."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator.proxy.get_dcdc_data.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )
        coordinator.proxy.get_ep_reserve.side_effect = TimeoutError("timeout")

        with caplog.at_level("DEBUG"):
            await coordinator._async_detect_capabilities()

        assert coordinator.capabilities["dcdc"] is None
        assert coordinator.capabilities["ep_reserve"] is None
        assert coordinator.has_capability("dcdc") is False
        assert "dcdc" in coordinator._pending_capability_probes
        assert "failed transiently" in caplog.text
        assert sleep.await_count == 2
        assert not [
            record for record in caplog.records if record.levelname == "WARNING"
        ]

    @pytest.mark.asyncio
    async def test_not_available_is_definitive_unsupported(
        self, coordinator, monkeypatch
    ):
        """RSCP_ERR_NOT_AVAILABLE is a clear not-supported answer, not a timeout."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator.proxy.get_dcdc_data.side_effect = HomeAssistantError(
            "Communication Failure: E3DC not available"
        )

        await coordinator._async_detect_capabilities()

        assert coordinator.capabilities["dcdc"] is False
        assert coordinator.proxy.get_dcdc_data.call_count == 1
        assert sleep.await_count == 0

    @pytest.mark.asyncio
    async def test_transient_probe_retries_then_succeeds(
        self, coordinator, monkeypatch
    ):
        """A transient startup hiccup is retried before giving up."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator.proxy.get_dcdc_data.side_effect = [
            HomeAssistantError("Communication Failure: Failed to send data"),
            {"state": "IDLE"},
        ]

        await coordinator._async_detect_capabilities()

        assert coordinator.capabilities["dcdc"] is True
        assert coordinator.proxy.get_dcdc_data.call_count == 2
        assert sleep.await_count == 1

    @pytest.mark.asyncio
    async def test_wallbox_probe_retries_then_succeeds(self, coordinator, monkeypatch):
        """Transient wallbox probe errors are retried as well."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.side_effect = [
            HomeAssistantError("Communication Failure: Failed to send data"),
            {"power_l1": 1, "power_l2": 0, "power_l3": 0},
        ]
        coordinator.proxy.get_wallbox_diagnostics.return_value = {"diag_errors": 0}
        coordinator.proxy.get_wallbox_auto_phase_switch.return_value = False

        await coordinator.async_detect_wallbox_capabilities()

        assert coordinator.capabilities["wallbox_phases"] is True
        assert coordinator.proxy.get_wallbox_phase_data.call_count == 2
        assert sleep.await_count == 1

    @pytest.mark.asyncio
    async def test_farm_controller_skips_pvi_probe(self, coordinator):
        """Farm controllers do not probe local PVI data."""
        coordinator._isFarmController = True
        coordinator.proxy.get_pvi_on_grid.side_effect = AssertionError(
            "must not be called"
        )

        await coordinator._async_detect_capabilities()

        assert "pvi_extended" not in coordinator.capabilities

    @pytest.mark.asyncio
    async def test_wallbox_capabilities(self, coordinator):
        """Per-wallbox probes detect phase metering and diagnostics."""
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.return_value = {
            "power_l1": 1,
            "power_l2": 3379,
            "power_l3": 3420,
            "energy_l1": 740,
        }
        coordinator.proxy.get_wallbox_diagnostics.return_value = {
            "diag_errors": 0,
            "diag_warnings": 0,
            "diag_temp_1": 25.5,
            "diag_temp_2": None,
        }

        await coordinator.async_detect_wallbox_capabilities()

        assert coordinator.has_capability("wallbox_phases")
        assert coordinator.has_capability("wallbox_diag")

    @pytest.mark.asyncio
    async def test_wallbox_capability_placeholder_values(self, coordinator):
        """Placeholder values from unsupported wallbox tags are rejected."""
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.return_value = {
            "power_l1": None,
            "power_l2": "ERROR",
            "energy_l1": 2.8e-43,
        }
        coordinator.proxy.get_wallbox_diagnostics.side_effect = HomeAssistantError(
            "Communication Failure: E3DC not available"
        )

        await coordinator.async_detect_wallbox_capabilities()

        assert coordinator.capabilities["wallbox_phases"] is False
        assert coordinator.capabilities["wallbox_diag"] is False

    @pytest.mark.asyncio
    async def test_wallbox_capabilities_are_tracked_per_wallbox(self, coordinator):
        """Capabilities of one wallbox must not leak to another wallbox."""
        coordinator._wallboxes = [
            {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
            {"index": 1, "key": "wb1", "deviceInfo": MagicMock()},
        ]
        coordinator.proxy.get_wallbox_phase_data.side_effect = [
            HomeAssistantError("Communication Failure: E3DC not available"),
            {"power_l1": 1, "energy_l1": 740},
        ]
        coordinator.proxy.get_wallbox_diagnostics.side_effect = [
            {"diag_errors": 0},
            HomeAssistantError("Communication Failure: E3DC not available"),
        ]
        coordinator.proxy.get_wallbox_auto_phase_switch.side_effect = [
            False,
            HomeAssistantError("Communication Failure: E3DC not available"),
        ]

        await coordinator.async_detect_wallbox_capabilities()

        assert not coordinator.has_wallbox_capability(0, "wallbox_phases")
        assert coordinator.has_wallbox_capability(1, "wallbox_phases")
        assert coordinator.has_wallbox_capability(0, "wallbox_diag")
        assert not coordinator.has_wallbox_capability(1, "wallbox_diag")
        assert coordinator.has_wallbox_capability(0, "wallbox_auto_phase")
        assert not coordinator.has_wallbox_capability(1, "wallbox_auto_phase")
        # Aggregate flags are True when at least one wallbox supports a feature.
        assert coordinator.has_capability("wallbox_phases")
        assert coordinator.has_capability("wallbox_diag")
        assert coordinator.has_capability("wallbox_auto_phase")

    @pytest.mark.asyncio
    async def test_unknown_capability_retries_once_and_schedules_reload(
        self, coordinator, monkeypatch
    ):
        """A transient startup probe can resolve later without a manual reload."""
        coordinator._capabilities = {"peak_shaving": None}
        coordinator._pending_capability_probes = {
            "peak_shaving": coordinator.proxy.get_peak_shaving_power
        }
        coordinator._capability_retry_ready_at = 0
        coordinator.proxy.get_peak_shaving_power.return_value = 4000
        reload = MagicMock()
        monkeypatch.setattr(
            "homeassistant.config_entries.ConfigEntries.async_schedule_reload",
            reload,
        )

        await coordinator._async_retry_unknown_capabilities()

        assert coordinator.capabilities["peak_shaving"] is True
        assert "peak_shaving" not in coordinator._pending_capability_probes
        reload.assert_called_once_with(coordinator.config_entry.entry_id)

    @pytest.mark.asyncio
    async def test_unknown_capability_stays_pending_with_backoff(self, coordinator):
        """A transient failure keeps retrying with backoff instead of false caching."""
        coordinator._capabilities = {"peak_shaving": None}
        coordinator._pending_capability_probes = {
            "peak_shaving": coordinator.proxy.get_peak_shaving_power
        }
        coordinator._capability_retry_ready_at = 0
        coordinator.proxy.get_peak_shaving_power.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )

        await coordinator._async_retry_unknown_capabilities()

        assert coordinator.capabilities["peak_shaving"] is None
        assert "peak_shaving" in coordinator._pending_capability_probes
        assert coordinator.proxy.get_peak_shaving_power.call_count == 1
        assert coordinator._capability_retry_attempts == 1
        assert coordinator._capability_retry_ready_at > 0

    @pytest.mark.asyncio
    async def test_unknown_capability_not_available_resolves_false(self, coordinator):
        """An explicit RSCP not-available answer clears the pending probe."""
        coordinator._capabilities = {"peak_shaving": None}
        coordinator._pending_capability_probes = {
            "peak_shaving": coordinator.proxy.get_peak_shaving_power
        }
        coordinator._capability_retry_ready_at = 0
        coordinator.proxy.get_peak_shaving_power.side_effect = HomeAssistantError(
            "Communication Failure: E3DC not available"
        )

        await coordinator._async_retry_unknown_capabilities()

        assert coordinator.capabilities["peak_shaving"] is False
        assert "peak_shaving" not in coordinator._pending_capability_probes
        assert not coordinator._pending_wallbox_probes

    @pytest.mark.asyncio
    async def test_wallbox_probe_transient_failure_is_retried_later(
        self, coordinator, monkeypatch
    ):
        """Transient wallbox probe failures are not lost until manual reload."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )
        coordinator.proxy.get_wallbox_diagnostics.return_value = {"diag_errors": 0}
        coordinator.proxy.get_wallbox_auto_phase_switch.return_value = False

        await coordinator.async_detect_wallbox_capabilities()

        assert coordinator._wallbox_capabilities[0]["wallbox_phases"] is None
        assert (0, "wallbox_phases") in coordinator._pending_wallbox_probes
        assert coordinator.has_capability("wallbox_phases") is False

        coordinator._capability_retry_ready_at = 0
        coordinator.proxy.get_wallbox_phase_data.side_effect = None
        coordinator.proxy.get_wallbox_phase_data.return_value = {"power_l1": 1}
        reload = MagicMock()
        monkeypatch.setattr(
            "homeassistant.config_entries.ConfigEntries.async_schedule_reload",
            reload,
        )

        await coordinator._async_retry_unknown_capabilities()

        assert coordinator.has_wallbox_capability(0, "wallbox_phases") is True
        assert coordinator.has_capability("wallbox_phases") is True
        assert (0, "wallbox_phases") not in coordinator._pending_wallbox_probes
        reload.assert_called_once_with(coordinator.config_entry.entry_id)

    @pytest.mark.asyncio
    async def test_wallbox_probe_still_transient_stays_pending(
        self, coordinator, monkeypatch
    ):
        """A still-transient wallbox retry remains pending with backoff."""
        sleep = AsyncMock()
        monkeypatch.setattr(
            "custom_components.e3dc_rscp.coordinator.asyncio.sleep", sleep
        )
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )
        coordinator.proxy.get_wallbox_diagnostics.return_value = {"diag_errors": 0}
        coordinator.proxy.get_wallbox_auto_phase_switch.return_value = False

        await coordinator.async_detect_wallbox_capabilities()
        coordinator._capability_retry_ready_at = 0

        await coordinator._async_retry_unknown_capabilities()

        assert coordinator._wallbox_capabilities[0]["wallbox_phases"] is None
        assert (0, "wallbox_phases") in coordinator._pending_wallbox_probes
        assert coordinator._capability_retry_ready_at > 0

    @pytest.mark.asyncio
    async def test_network_probe_result_reused_at_startup(self, coordinator):
        """Static network info is not requested twice during setup."""
        network = {
            "ip_address": "192.168.1.10",
            "subnet_mask": "255.255.255.0",
            "gateway": "192.168.1.1",
            "dns": "1.1.1.1",
            "dhcp_status": True,
        }
        coordinator.proxy.get_network_info.return_value = network

        await coordinator._async_detect_capabilities()
        assert coordinator.proxy.get_network_info.call_count == 1

        await coordinator._load_static_system_info()

        assert coordinator.proxy.get_network_info.call_count == 1
        assert coordinator.data["sys-ip-address"] == "192.168.1.10"
        assert coordinator.data["sys-gateway"] == "192.168.1.1"

    @pytest.mark.asyncio
    async def test_wallbox_detection_resets_refresh_timers(self, coordinator):
        """After wallbox detection the next poll loads wallbox settings promptly."""
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_phase_data.return_value = {"power_l1": 1}
        coordinator.proxy.get_wallbox_diagnostics.return_value = {"diag_errors": 0}
        coordinator.proxy.get_wallbox_auto_phase_switch.return_value = True
        coordinator._next_slow_update = 10**12
        coordinator._next_medium_update = 10**12

        await coordinator.async_detect_wallbox_capabilities()

        assert coordinator._next_slow_update == 0
        assert coordinator._next_medium_update == 0

    @pytest.mark.asyncio
    async def test_no_wallboxes_skips_wallbox_probes(self, coordinator):
        """Without wallboxes no per-wallbox requests are made."""
        await coordinator.async_detect_wallbox_capabilities()

        coordinator.proxy.get_wallbox_phase_data.assert_not_called()
        coordinator.proxy.get_wallbox_diagnostics.assert_not_called()
        assert coordinator.has_capability("wallbox_phases") is False


class TestNoRegistryCleanup:
    """Registry entries must never be removed automatically."""

    def test_cleanup_helper_removed(self):
        """The unsafe cleanup helper is not part of the integration anymore."""
        assert not hasattr(integration_init, "_async_cleanup_unsupported_entities")
        assert not hasattr(integration_init, "_CAPABILITY_ENTITY_KEYS")
        assert not hasattr(integration_init, "_CAPABILITY_ENTITY_SUFFIXES")

    def test_math_import_used(self):
        """Sanity check for finite placeholder detection."""
        assert math.isfinite(1.0)

    @pytest.mark.asyncio
    async def test_removed_definitions_are_cleaned_up_by_domain(
        self, hass, config_entry
    ):
        """Only obsolete entity definitions are removed, never same-key sensors."""
        ent_reg = er.async_get(hass)

        def _add(domain: str, key: str, platform: str = DOMAIN):
            return ent_reg.async_get_or_create(
                domain,
                platform,
                f"cleanup_uid_{key}",
                config_entry=config_entry if platform == DOMAIN else None,
                translation_key=key,
            )

        obsolete_resistance = _add("sensor", "bat-measured-resistance")
        obsolete_fuse_number = _add("number", "ems-max-fuse-power")
        obsolete_connected_number = _add("number", "ems-connected-power")
        obsolete_overload_binary = _add("binary_sensor", "ems-ep-overload")
        current_fuse_sensor = _add("sensor", "ems-max-fuse-power")
        current_overload_sensor = _add("sensor", "ems-ep-overload")
        current_number = _add("number", "ems-ep-reserve")
        foreign_number = _add("number", "ems-connected-power", platform="other")

        await integration_init._async_cleanup_removed_definitions(hass, config_entry)

        assert ent_reg.async_get(obsolete_resistance.entity_id) is None
        assert ent_reg.async_get(obsolete_fuse_number.entity_id) is None
        assert ent_reg.async_get(obsolete_connected_number.entity_id) is None
        assert ent_reg.async_get(obsolete_overload_binary.entity_id) is None
        assert ent_reg.async_get(current_fuse_sensor.entity_id) is not None
        assert ent_reg.async_get(current_overload_sensor.entity_id) is not None
        assert ent_reg.async_get(current_number.entity_id) is not None
        assert ent_reg.async_get(foreign_number.entity_id) is not None
