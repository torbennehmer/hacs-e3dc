"""Tests for control entity error handling, defaults and translations."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import button as button_platform
from custom_components.e3dc_rscp import number as number_platform
from custom_components.e3dc_rscp import select as select_platform
from custom_components.e3dc_rscp import switch as switch_platform
from custom_components.e3dc_rscp.const import DOMAIN

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)


def _select_description(**overrides):
    values = {
        "key": "ems-regulator-mode",
        "translation_key": "ems-regulator-mode",
        "options": ["0", "1", "2"],
    }
    values.update(overrides)
    return select_platform.E3DCSelectEntityDescription(**values)


class TestSelectEntity:
    """Select entities must not show options before a successful write."""

    @pytest.mark.asyncio
    async def test_failed_select_keeps_old_option(self, coordinator):
        coordinator._mydata["ems-regulator-mode"] = "0"
        description = _select_description(
            async_select_option_action=AsyncMock(
                side_effect=HomeAssistantError("write failed")
            )
        )
        entity = select_platform.E3DCSelect(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        with pytest.raises(HomeAssistantError):
            await entity.async_select_option("1")

        assert entity.current_option == "0"
        entity.async_write_ha_state.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_select_updates_option(self, coordinator):
        coordinator._mydata["ems-regulator-mode"] = "0"

        async def action(coord, option):
            coord._mydata["ems-regulator-mode"] = option

        description = _select_description(async_select_option_action=action)
        entity = select_platform.E3DCSelect(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        await entity.async_select_option("1")

        assert entity.current_option == "1"
        entity.async_write_ha_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_false_action_result_raises(self, coordinator):
        description = _select_description(
            async_select_option_action=AsyncMock(return_value=False)
        )
        entity = select_platform.E3DCSelect(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()
        with pytest.raises(HomeAssistantError):
            await entity.async_select_option("1")

    @pytest.mark.parametrize("value", ["9", "unknown", "", 99])
    def test_unknown_readback_value_is_not_exposed(self, coordinator, value):
        coordinator._mydata["ems-regulator-mode"] = value
        entity = select_platform.E3DCSelect(
            coordinator, _select_description(), "uid", {}
        )
        assert entity.current_option is None
        assert entity._attr_current_option is None

    def test_valid_readback_value_is_exposed(self, coordinator):
        coordinator._mydata["ems-regulator-mode"] = 1
        entity = select_platform.E3DCSelect(
            coordinator, _select_description(), "uid", {}
        )
        assert entity.current_option == "1"


class TestSwitchEntity:
    """Switches must not optimistically change state on failure."""

    def _description(self, **overrides):
        values = {
            "key": "ems-ep-wallbox-allow",
            "translation_key": "ems-ep-wallbox-allow",
        }
        values.update(overrides)
        return switch_platform.E3DCSwitchEntityDescription(**values)

    @pytest.mark.asyncio
    async def test_failed_turn_on_keeps_state(self, coordinator):
        coordinator._mydata["ems-ep-wallbox-allow"] = False
        description = self._description(
            async_turn_on_action=AsyncMock(
                side_effect=HomeAssistantError("write failed")
            )
        )
        entity = switch_platform.E3DCSwitch(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        with pytest.raises(HomeAssistantError):
            await entity.async_turn_on()

        assert entity.is_on is False
        entity.async_write_ha_state.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_turn_on(self, coordinator):
        coordinator._mydata["ems-ep-wallbox-allow"] = False
        description = self._description(
            async_turn_on_action=AsyncMock(return_value=None)
        )
        entity = switch_platform.E3DCSwitch(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        await entity.async_turn_on()

        assert entity.is_on is True
        entity.async_write_ha_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_on_turn_off_and_false_result(self, coordinator):
        coordinator._mydata["ems-ep-wallbox-allow"] = True
        desc_error = self._description(
            async_turn_off_action=AsyncMock(
                side_effect=HomeAssistantError("write failed")
            )
        )
        entity = switch_platform.E3DCSwitch(coordinator, desc_error, "uid", {})
        entity.async_write_ha_state = MagicMock()
        with pytest.raises(HomeAssistantError):
            await entity.async_turn_off()
        assert entity.is_on is True

        desc_false = self._description(
            async_turn_off_action=AsyncMock(return_value=False)
        )
        entity2 = switch_platform.E3DCSwitch(coordinator, desc_false, "uid2", {})
        entity2.async_write_ha_state = MagicMock()
        with pytest.raises(HomeAssistantError):
            await entity2.async_turn_off()


class TestNumberEntity:
    """Numbers must only show values after a successful write."""

    def _description(self, **overrides):
        values = {
            "key": "ems-ep-delay",
            "translation_key": "ems-ep-delay",
        }
        values.update(overrides)
        return number_platform.E3DCNumberEntityDescription(**values)

    @pytest.mark.asyncio
    async def test_failed_set_keeps_old_value(self, coordinator):
        coordinator._mydata["ems-ep-delay"] = 50
        description = self._description(
            async_set_native_value_action=AsyncMock(
                side_effect=HomeAssistantError("write failed")
            )
        )
        entity = number_platform.E3DCNumber(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(500)

        assert entity.native_value == 50
        entity.async_write_ha_state.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_set_updates_value(self, coordinator):
        coordinator._mydata["ems-ep-delay"] = 50
        description = self._description(
            async_set_native_value_action=AsyncMock(return_value=None)
        )
        entity = number_platform.E3DCNumber(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()

        await entity.async_set_native_value(500)

        assert entity.native_value == 500
        entity.async_write_ha_state.assert_called_once()

    @pytest.mark.asyncio
    async def test_false_result_raises(self, coordinator):
        description = self._description(
            async_set_native_value_action=AsyncMock(return_value=False)
        )
        entity = number_platform.E3DCNumber(coordinator, description, "uid", {})
        entity.async_write_ha_state = MagicMock()
        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(500)


class TestButtonEntity:
    """Buttons propagate failures instead of silently ignoring them."""

    def _description(self, **overrides):
        values = {
            "key": "confirm-errors",
            "translation_key": "confirm-errors",
        }
        values.update(overrides)
        return button_platform.E3DCButtonEntityDescription(**values)

    @pytest.mark.asyncio
    async def test_error_propagates(self, coordinator):
        description = self._description(
            async_press_action=AsyncMock(side_effect=HomeAssistantError("write failed"))
        )
        entity = button_platform.E3DCButton(coordinator, description, "uid", {})
        with pytest.raises(HomeAssistantError):
            await entity.async_press()

    @pytest.mark.asyncio
    async def test_false_result_raises(self, coordinator):
        description = self._description(
            async_press_action=AsyncMock(return_value=False)
        )
        entity = button_platform.E3DCButton(coordinator, description, "uid", {})
        with pytest.raises(HomeAssistantError):
            await entity.async_press()

    @pytest.mark.asyncio
    async def test_success(self, coordinator):
        description = self._description(async_press_action=AsyncMock(return_value=None))
        entity = button_platform.E3DCButton(coordinator, description, "uid", {})
        await entity.async_press()


class TestControlDefinitions:
    """Entity definitions, defaults and capability mappings."""

    def test_number_definitions(self):
        descriptions = {
            description.key: description
            for description in number_platform.NUMBER_DESCRIPTIONS
        }
        assert descriptions["ems-ep-delay"].native_max_value == 255
        assert (
            descriptions["pvi-derate-to-power"].entity_registry_enabled_default is False
        )
        assert "ems-max-fuse-power" not in descriptions
        assert "ems-connected-power" not in descriptions
        assert number_platform._NUMBER_CAPABILITY_KEYS == {
            "ems-peak-shaving-power": "peak_shaving",
            "ems-ep-delay": "ep_delay",
            "pvi-derate-to-power": "pvi_extended:0",
        }

    @pytest.mark.asyncio
    async def test_switch_setup_applies_capability_gating(
        self, hass, config_entry, coordinator
    ):
        coordinator._capabilities = {
            "ep_wallbox": False,
            "error_buzzer": True,
            "pvi_device_silence": False,
            "battery_training": False,
        }
        coordinator._wallboxes = []
        hass.data.setdefault(DOMAIN, {})[config_entry.unique_id] = coordinator
        add_entities = MagicMock()

        await switch_platform.async_setup_entry(hass, config_entry, add_entities)

        entities = add_entities.call_args.args[0]
        keys = {entity.entity_description.key for entity in entities}
        assert "ems-error-buzzer" in keys
        for key in (
            "ems-ep-wallbox-allow",
            "pvi-device-silence",
            "bat-training-mode",
            "ems-balanced-phases",
        ):
            assert key not in keys

    def test_switch_definitions(self):
        descriptions = {
            description.key: description for description in switch_platform.SWITCHES
        }
        for key in (
            "ems-ep-wallbox-allow",
            "ems-error-buzzer",
            "pvi-device-silence",
            "bat-training-mode",
        ):
            assert key in descriptions
            assert key in switch_platform._SWITCH_CAPABILITY_KEYS
        assert "ems-balanced-phases" not in descriptions
        for key in ("ems-error-buzzer", "pvi-device-silence", "bat-training-mode"):
            assert descriptions[key].entity_registry_enabled_default is False

    def test_button_definitions(self):
        descriptions = {
            description.key: description for description in button_platform.BUTTONS
        }
        assert {
            "start-emergency-power-test",
            "confirm-errors",
            "restart-application",
        }.issubset(descriptions)
        assert (
            descriptions["restart-application"].entity_registry_enabled_default is False
        )

    @pytest.mark.parametrize("language", ["en", "de", "strings"])
    def test_control_translations(self, language):
        if language == "strings":
            path = TRANSLATIONS_DIR.parent / "strings.json"
        else:
            path = TRANSLATIONS_DIR / f"{language}.json"
        data = json.loads(path.read_text())
        entity = data["entity"]
        for key in (
            "ems-peak-shaving-power",
            "ems-ep-delay",
            "pvi-derate-to-power",
        ):
            assert key in entity["number"]
        for key in (
            "ems-ep-wallbox-allow",
            "ems-error-buzzer",
            "pvi-device-silence",
            "bat-training-mode",
            "wallbox-auto-phase-switch",
        ):
            assert key in entity["switch"]
        for key in (
            "start-emergency-power-test",
            "confirm-errors",
            "restart-application",
            "wallbox-abort-charging",
        ):
            assert key in entity["button"]
        for key in (
            "ems-regulator-mode",
            "ems-regulator-strategy",
            "ems-generator-mode",
        ):
            assert key in entity["select"]
        assert set(entity["select"]["ems-regulator-mode"]["state"]) == {
            str(i) for i in range(8)
        }
        assert set(entity["select"]["ems-regulator-strategy"]["state"]) == {
            "0",
            "1",
            "2",
        }
        assert set(entity["select"]["ems-generator-mode"]["state"]) == {"1", "2"}


def test_pvi_derate_number_requires_per_inverter_capability(
    hass, config_entry, coordinator
):
    """PVI derate number is created when the per-inverter capability exists."""
    coordinator._capabilities = {
        "peak_shaving": False,
        "ep_delay": False,
        "pvi_extended": True,
        "pvi_extended:0": False,
    }
    coordinator._wallboxes = []
    hass.data.setdefault(DOMAIN, {})[config_entry.unique_id] = coordinator
    add_entities = MagicMock()
    import asyncio

    asyncio.run(number_platform.async_setup_entry(hass, config_entry, add_entities))
    keys = {entity.entity_description.key for entity in add_entities.call_args.args[0]}
    assert "pvi-derate-to-power" not in keys

    coordinator._capabilities["pvi_extended:0"] = True
    add_entities.reset_mock()
    asyncio.run(number_platform.async_setup_entry(hass, config_entry, add_entities))
    keys = {entity.entity_description.key for entity in add_entities.call_args.args[0]}
    assert "pvi-derate-to-power" in keys


def test_risky_button_translations_not_in_config_pr():
    """Translations for risky actions belong to the separate risky PR."""
    files = [
        TRANSLATIONS_DIR.parent / "strings.json",
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    risky_keys = {
        "system-reboot",
        "pvi-self-test",
        "discharge-until-empty",
        "dcdc-idle",
        "wallbox-charge-full",
    }
    for path in files:
        data = json.loads(path.read_text())
        buttons = data["entity"].get("button", {})
        assert risky_keys.isdisjoint(buttons), (path, risky_keys & set(buttons))
