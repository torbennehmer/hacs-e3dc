"""Tests for update status mapping and system binary sensor translations."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp import binary_sensor as binary_sensor_platform
from custom_components.e3dc_rscp import sensor as sensor_platform
from custom_components.e3dc_rscp.coordinator import (
    UPDATE_STATUS_OPTIONS,
    _map_update_status,
)

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "idle"),
        (1, "checking"),
        (2, "updating-modules"),
        (3, "updating-hardware"),
        ("2", "updating-modules"),
        (4, None),
        (-1, None),
        ("unknown", None),
        (None, None),
        (True, None),
    ],
)
def test_map_update_status(value, expected):
    """Raw values map to translated enum keys; unknown values become None."""
    assert _map_update_status(value) == expected


@pytest.mark.asyncio
async def test_system_info_loader_maps_update_status(coordinator, hass):
    """Loader stores mapped enum state and None for unknown raw values."""
    coordinator._capabilities["sys_update"] = True
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        domain="sensor",
        platform="e3dc_rscp",
        unique_id=f"{coordinator.uid}_sys-update-status",
        config_entry=coordinator.config_entry,
    )
    coordinator.proxy.get_update_status.return_value = 2
    await coordinator._load_and_process_system_info_extended(
        include_server=False, include_slow=True
    )
    assert coordinator._mydata["sys-update-status"] == "updating-modules"

    coordinator.proxy.get_update_status.return_value = 99
    await coordinator._load_and_process_system_info_extended(
        include_server=False, include_slow=True
    )
    assert coordinator._mydata["sys-update-status"] is None


def test_system_binary_sensor_and_update_sensor_definitions():
    """Rebooting sensor has no device class; update sensor is an enum."""
    binary = {
        description.key: description
        for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
    }
    assert binary["sys-system-rebooting"].device_class is None

    sensors = {
        description.key: description
        for description in sensor_platform.SENSOR_DESCRIPTIONS
    }
    update = sensors["sys-update-status"]
    assert update.device_class == SensorDeviceClass.ENUM
    assert update.options == list(UPDATE_STATUS_OPTIONS)


def test_system_info_state_translations():
    """EN, DE and source translations provide names and state labels."""
    expected = {
        "strings": {
            "reboot_name": "System restart",
            "reboot_on": "In progress",
            "reboot_off": "No restart",
            "idle": "Idle",
            "checking": "Checking for updates",
            "updating-modules": "Updating modules and files",
            "updating-hardware": "Updating hardware",
        },
        "en": {
            "reboot_name": "System restart",
            "reboot_on": "In progress",
            "reboot_off": "No restart",
            "idle": "Idle",
            "checking": "Checking for updates",
            "updating-modules": "Updating modules and files",
            "updating-hardware": "Updating hardware",
        },
        "de": {
            "reboot_name": "Systemneustart",
            "reboot_on": "Läuft gerade",
            "reboot_off": "Kein Neustart",
            "idle": "Leerlauf",
            "checking": "Suche nach Updates",
            "updating-modules": "Module und Dateien werden aktualisiert",
            "updating-hardware": "Hardware wird aktualisiert",
        },
    }
    for language, labels in expected.items():
        path = (
            Path("custom_components/e3dc_rscp/strings.json")
            if language == "strings"
            else TRANSLATIONS_DIR / f"{language}.json"
        )
        data = json.loads(path.read_text())
        reboot = data["entity"]["binary_sensor"]["sys-system-rebooting"]
        assert reboot["name"] == labels["reboot_name"]
        assert reboot["state"]["on"] == labels["reboot_on"]
        assert reboot["state"]["off"] == labels["reboot_off"]
        update = data["entity"]["sensor"]["sys-update-status"]
        assert set(update["state"]) == set(UPDATE_STATUS_OPTIONS)
        for option in UPDATE_STATUS_OPTIONS:
            assert update["state"][option] == labels[option]
