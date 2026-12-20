"""Tests for entity descriptions, capability gating and translations."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.e3dc_rscp import binary_sensor as binary_sensor_platform
from custom_components.e3dc_rscp import sensor as sensor_platform

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)


def _descriptions_by_key():
    return {
        description.key: description
        for description in sensor_platform.SENSOR_DESCRIPTIONS
    }


class TestSensorDefaults:
    """Default enablement and entity types of new monitoring sensors."""

    def test_noisy_diagnostic_sensors_disabled_by_default(self):
        sensors = _descriptions_by_key()
        for key in (
            "dcdc-substate",
            "dcdc-u-bat",
            "dcdc-u-dcl",
            "dcdc-i-bat",
            "dcdc-i-dcl",
            "dcdc-p-bat",
            "dcdc-p-dcl",
            "sys-fs_size",
            "sys-ip-address",
            "sys-update-status",
            "bat-bpm-status",
            "ems-used_charge_limit",
            "ems-used_discharge_limit",
            "ems-ep-reserve",
            "ems-peak-shaving-power",
            "ems-max-fuse-power",
            "ems-connected-power",
            "ems-ep-delay",
        ):
            assert sensors[key].entity_registry_enabled_default is False, key

    def test_useful_sensors_enabled_by_default(self):
        sensors = _descriptions_by_key()
        for key in (
            "dcdc-state",
            "pvi-last-error",
            "sys-fs_use_percent",
            "bat-max-cell-voltage",
            "bat-min-cell-voltage",
            "ems-remaining-charge-power",
            "ems-remaining-discharge-power",
        ):
            assert sensors[key].entity_registry_enabled_default is not False, key

    def test_installer_values_are_read_only_sensors(self):
        sensors = _descriptions_by_key()
        assert "ems-max-fuse-power" in sensors
        assert "ems-connected-power" in sensors
        assert sensors["ems-max-fuse-power"].entity_registry_enabled_default is False
        assert sensors["ems-connected-power"].entity_registry_enabled_default is False

        number_source = (
            Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "number.py"
        ).read_text()
        assert "ems-max-fuse-power" not in number_source
        assert "ems-connected-power" not in number_source


class TestCapabilityGating:
    """Capability maps gate all optional entities."""

    def test_sensor_capability_mapping(self):
        coordinator = MagicMock()
        coordinator.has_capability.side_effect = lambda name: name == "dcdc"
        assert sensor_platform._capability_allows(coordinator, "dcdc-state") is True
        assert (
            sensor_platform._capability_allows(coordinator, "pvi-last-error") is False
        )
        assert sensor_platform._capability_allows(coordinator, "gtw-sensor") is True

    def test_binary_sensor_capability_mapping(self):
        coordinator = MagicMock()
        coordinator.has_capability.side_effect = lambda name: name == "generator"
        assert (
            binary_sensor_platform._capability_allows(
                coordinator, "ems-generator-state"
            )
            is True
        )
        assert (
            binary_sensor_platform._capability_allows(coordinator, "pvi-on-grid")
            is False
        )
        assert (
            binary_sensor_platform._capability_allows(coordinator, "system-other")
            is True
        )

    def test_all_new_sensor_keys_are_mapped(self):
        mapped = {
            key
            for keys in sensor_platform._CAPABILITY_SENSOR_KEYS.values()
            for key in keys
        }
        assert {
            "dcdc-state",
            "pvi-last-error",
            "sys-fs_use_percent",
            "sys-ip-address",
            "sys-update-status",
            "bat-max-cell-voltage",
            "bat-bpm-status",
            "ems-remaining-charge-power",
            "ems-used_charge_limit",
            "ems-ep-reserve",
            "ems-peak-shaving-power",
            "ems-max-fuse-power",
            "ems-connected-power",
            "ems-ep-delay",
        }.issubset(mapped)

    def test_all_new_binary_sensors_are_mapped(self):
        mapped = {
            key
            for keys in binary_sensor_platform._CAPABILITY_BINARY_SENSOR_KEYS.values()
            for key in keys
        }
        assert {
            "sys-server-online",
            "sys-system-rebooting",
            "pvi-on-grid",
            "ems-generator-state",
        } == mapped

    def test_removed_overload_binary_sensor_is_not_present(self):
        keys = {
            description.key
            for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
        }
        assert "ems-ep-overload" not in keys
        from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

        assert not hasattr(E3DCProxy, "get_emergency_power_overload_status")


class TestTranslations:
    """Every new entity has EN, DE and strings.json translations."""

    @pytest.mark.parametrize("language", ["en", "de", "strings"])
    def test_sensor_and_binary_sensor_translation_keys_exist(self, language):
        if language == "strings":
            path = TRANSLATIONS_DIR.parent / "strings.json"
        else:
            path = TRANSLATIONS_DIR / f"{language}.json"
        data = json.loads(path.read_text())
        sensor_keys = {
            "dcdc-state",
            "dcdc-substate",
            "dcdc-u-bat",
            "dcdc-u-dcl",
            "dcdc-i-bat",
            "dcdc-i-dcl",
            "dcdc-p-bat",
            "dcdc-p-dcl",
            "pvi-last-error",
            "pvi-apparent_l1",
            "pvi-apparent_l2",
            "pvi-apparent_l3",
            "pvi-reactive_l1",
            "pvi-reactive_l2",
            "pvi-reactive_l3",
            "pvi-ac-energy_l1",
            "pvi-ac-energy_l2",
            "pvi-ac-energy_l3",
            "sys-fs_use_percent",
            "sys-fs_size",
            "sys-ip-address",
            "sys-update-status",
            "bat-max-cell-voltage",
            "bat-min-cell-voltage",
            "bat-bpm-status",
            "ems-remaining-charge-power",
            "ems-remaining-discharge-power",
            "ems-used_charge_limit",
            "ems-used_discharge_limit",
            "ems-ep-reserve",
            "ems-peak-shaving-power",
            "ems-max-fuse-power",
            "ems-connected-power",
            "ems-ep-delay",
        }
        for description in sensor_platform.SENSOR_DESCRIPTIONS:
            if description.key in sensor_keys:
                assert description.translation_key in data["entity"]["sensor"], (
                    f"{language}: missing sensor {description.translation_key}"
                )
        for description in binary_sensor_platform.SENSOR_DESCRIPTIONS:
            if description.key in (
                "sys-server-online",
                "sys-system-rebooting",
                "pvi-on-grid",
                "ems-generator-state",
            ):
                assert description.translation_key in data["entity"]["binary_sensor"], (
                    f"{language}: missing binary_sensor {description.translation_key}"
                )
