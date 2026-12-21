"""Tests for configuration controls and low-risk coordinator actions."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError


class TestRegulatorOptions:
    """Regulator mode options are derived from the supported-modes bitmask."""

    def test_bitmask_options(self, coordinator):
        coordinator._supported_regulator_modes = 7
        assert coordinator.regulator_mode_options == ["0", "1", "2"]

    def test_partial_bitmask_options(self, coordinator):
        coordinator._supported_regulator_modes = 0b101
        assert coordinator.regulator_mode_options == ["0", "2"]

    def test_full_bitmask_options(self, coordinator):
        coordinator._supported_regulator_modes = 0xFF
        assert coordinator.regulator_mode_options == [str(i) for i in range(8)]

    @pytest.mark.parametrize("mask", [None, 0, "7", True, MagicMock()])
    def test_fallback_options(self, coordinator, mask):
        coordinator._supported_regulator_modes = mask
        assert coordinator.regulator_mode_options == ["0", "1", "2"]

    @pytest.mark.asyncio
    async def test_capability_probe_stores_mask(self, coordinator):
        coordinator.proxy.get_supported_regulator_modes.return_value = 5
        await coordinator._async_detect_capabilities()
        assert coordinator.has_capability("regulator")
        assert coordinator._supported_regulator_modes == 5
        assert coordinator.regulator_mode_options == ["0", "2"]


class TestCoordinatorSetters:
    """Setters update state only after success and raise on failure."""

    @pytest.mark.asyncio
    async def test_setter_raises_on_communication_error(self, coordinator):
        coordinator.proxy.set_regulator_mode.side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )
        coordinator._mydata["ems-regulator-mode"] = "0"

        with pytest.raises(HomeAssistantError, match="set regulator mode"):
            await coordinator.async_set_regulator_mode(1)

        assert coordinator.data["ems-regulator-mode"] == "0"

    @pytest.mark.asyncio
    async def test_setter_raises_when_device_rejects(self, coordinator):
        coordinator.proxy.confirm_errors.return_value = False
        with pytest.raises(HomeAssistantError, match="device rejected"):
            await coordinator.async_confirm_errors()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "value", "proxy_method", "key", "stored"),
        [
            (
                "async_set_peak_shaving_power",
                4000,
                "set_peak_shaving_power",
                "ems-peak-shaving-power",
                4000,
            ),
            ("async_set_ep_delay", 30, "set_ep_delay", "ems-ep-delay", 30),
            (
                "async_set_regulator_mode",
                1,
                "set_regulator_mode",
                "ems-regulator-mode",
                "1",
            ),
            (
                "async_set_regulator_strategy",
                2,
                "set_regulator_strategy",
                "ems-regulator-strategy",
                "2",
            ),
            (
                "async_set_generator_mode",
                2,
                "set_generator_mode",
                "ems-generator-mode",
                "2",
            ),
            (
                "async_set_error_buzzer",
                False,
                "set_error_buzzer_enabled",
                "ems-error-buzzer",
                False,
            ),
            (
                "async_set_pvi_device_silence",
                True,
                "set_pvi_device_silence",
                "pvi-device-silence",
                True,
            ),
            (
                "async_set_battery_training_mode",
                True,
                "set_battery_training_mode",
                "bat-training-mode",
                True,
            ),
            (
                "async_set_ep_wallbox_allow",
                True,
                "set_ep_wallbox_allow",
                "ems-ep-wallbox-allow",
                True,
            ),
            (
                "async_set_pvi_derate_to_power",
                5000,
                "set_pvi_derate_to_power",
                "pvi-derate-to-power",
                5000,
            ),
        ],
    )
    async def test_config_setters(
        self, coordinator, method, value, proxy_method, key, stored
    ):
        await getattr(coordinator, method)(value)
        getattr(coordinator.proxy, proxy_method).assert_called_once_with(value)
        assert coordinator.data[key] == stored

    @pytest.mark.asyncio
    async def test_wallbox_auto_phase_setter(self, coordinator):
        coordinator._wallboxes = [{"index": 1, "key": "wb1", "deviceInfo": MagicMock()}]
        await coordinator.async_set_wallbox_auto_phase_switch(True, 1)
        coordinator.proxy.set_wallbox_auto_phase_switch.assert_called_once_with(True, 1)
        assert coordinator.data["wb1-auto-phase-switch"] is True

    @pytest.mark.asyncio
    async def test_low_risk_actions_success(self, coordinator):
        coordinator.proxy.start_emergency_power_test.return_value = True
        coordinator.proxy.confirm_errors.return_value = True
        coordinator.proxy.restart_application.return_value = True
        coordinator.proxy.abort_wallbox_charging.return_value = True

        await coordinator.async_start_emergency_power_test()
        await coordinator.async_confirm_errors()
        await coordinator.async_restart_application()
        await coordinator.async_abort_wallbox_charging(0)

        coordinator.proxy.start_emergency_power_test.assert_called_once()
        coordinator.proxy.confirm_errors.assert_called_once()
        coordinator.proxy.restart_application.assert_called_once()
        coordinator.proxy.abort_wallbox_charging.assert_called_once_with(0)

    @pytest.mark.asyncio
    async def test_low_risk_action_error(self, coordinator):
        coordinator.proxy.abort_wallbox_charging.side_effect = HomeAssistantError(
            "Communication Failure: E3DC not available"
        )
        with pytest.raises(HomeAssistantError, match="abort wallbox charging"):
            await coordinator.async_abort_wallbox_charging(0)


class TestControlReadbackLoading:
    """Slow read-back loaders store switch/select states."""

    @pytest.mark.asyncio
    async def test_ems_extended_reads_control_states(self, coordinator, hass):
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        for key in (
            "ems-peak-shaving-power",
            "ems-ep-delay",
            "ems-max-fuse-power",
            "ems-connected-power",
        ):
            ent_reg.async_get_or_create(
                domain="sensor",
                platform="e3dc_rscp",
                unique_id=f"{coordinator.uid}_{key}",
                config_entry=coordinator.config_entry,
            )
        for name in (
            "peak_shaving",
            "ep_delay",
            "max_fuse_power",
            "connected_power",
            "regulator",
            "ep_wallbox",
            "error_buzzer",
            "battery_training",
            "pvi_device_silence",
        ):
            coordinator._capabilities[name] = True
        coordinator.proxy.get_peak_shaving_power.return_value = 3000
        coordinator.proxy.get_ep_delay.return_value = 10
        coordinator.proxy.get_max_fuse_power.return_value = 24150
        coordinator.proxy.get_connected_power.return_value = 7560
        coordinator.proxy.get_regulator_mode.return_value = 0
        coordinator.proxy.get_regulator_strategy.return_value = 1
        coordinator.proxy.get_ep_wallbox_allow.return_value = False
        coordinator.proxy.get_error_buzzer_enabled.return_value = False
        coordinator.proxy.get_battery_training_mode.return_value = 0
        coordinator.proxy.get_pvi_device_silence.return_value = False

        await coordinator._load_and_process_ems_extended()

        assert coordinator.data["ems-peak-shaving-power"] == 3000
        assert coordinator.data["ems-regulator-mode"] == "0"
        assert coordinator.data["ems-regulator-strategy"] == "1"
        assert coordinator.data["ems-ep-wallbox-allow"] is False
        assert coordinator.data["ems-error-buzzer"] is False
        assert coordinator.data["bat-training-mode"] is False
        assert coordinator.data["pvi-device-silence"] is False

    @pytest.mark.asyncio
    async def test_wallbox_settings_loader(self, coordinator):
        coordinator._wallbox_capabilities = {0: {"wallbox_auto_phase": True}}
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        coordinator.proxy.get_wallbox_auto_phase_switch.return_value = True

        await coordinator._load_and_process_wallbox_settings()

        assert coordinator.data["wb0-auto-phase-switch"] is True

    @pytest.mark.asyncio
    async def test_wallbox_settings_skipped_without_capability(self, coordinator):
        coordinator._wallbox_capabilities = {0: {"wallbox_auto_phase": False}}
        coordinator._wallboxes = [{"index": 0, "key": "wb0", "deviceInfo": MagicMock()}]
        await coordinator._load_and_process_wallbox_settings()
        coordinator.proxy.get_wallbox_auto_phase_switch.assert_not_called()

    @pytest.mark.asyncio
    async def test_pvi_silence_error_remains_none(self, coordinator):
        coordinator._capabilities["pvi_device_silence"] = True
        coordinator._capabilities["pvi_extended"] = False
        coordinator.proxy.get_pvi_device_silence.side_effect = HomeAssistantError(
            "Fatal error when talking to E3DC"
        )
        await coordinator._load_and_process_ems_extended()
        assert "pvi-device-silence" not in coordinator.data
