"""Tests for entity descriptions, capability gating and translations."""

from __future__ import annotations

import json
from pathlib import Path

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


def test_all_entity_keys_are_kebab_case():
    """Entity keys must not contain underscores because they become unique IDs."""
    descriptions = list(sensor_platform.SENSOR_DESCRIPTIONS) + list(
        binary_sensor_platform.SENSOR_DESCRIPTIONS
    )
    for description in descriptions:
        assert "_" not in description.key, description.key


def test_new_system_entities_disabled_by_default():
    """New monitoring entities are disabled by default to limit recorder load."""
    sensors = _descriptions_by_key()
    for key in (
        "sys-fs-use-percent",
        "sys-fs-size",
        "sys-ip-address",
        "sys-update-status",
    ):
        assert sensors[key].entity_registry_enabled_default is False, key
    binary = {
        description.key: description
        for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
    }
    for key in ("sys-server-online", "sys-system-rebooting"):
        assert binary[key].entity_registry_enabled_default is False, key


def test_system_capability_mapping():
    """Capability maps gate system entities."""

    class FakeCoordinator:
        def has_capability(self, name: str) -> bool:
            return name == "sys_fs_usage"

    coordinator = FakeCoordinator()
    assert sensor_platform._capability_allows(coordinator, "sys-fs-use-percent") is True
    assert sensor_platform._capability_allows(coordinator, "sys-ip-address") is False
    assert (
        binary_sensor_platform._capability_allows(coordinator, "sys-server-online")
        is False
    )


def test_translations_cover_new_entities():
    """All new static descriptions have English, German and source translations."""
    files = {
        "strings": Path("custom_components/e3dc_rscp/strings.json"),
        "en": TRANSLATIONS_DIR / "en.json",
        "de": TRANSLATIONS_DIR / "de.json",
    }
    data = {name: json.loads(path.read_text()) for name, path in files.items()}
    for key in (
        "sys-fs-use-percent",
        "sys-fs-size",
        "sys-ip-address",
        "sys-update-status",
    ):
        for name, content in data.items():
            assert key in content["entity"]["sensor"], (name, key)
    for key in ("sys-server-online", "sys-system-rebooting"):
        for name, content in data.items():
            assert key in content["entity"]["binary_sensor"], (name, key)


def test_filesystem_usage_has_percent_unit():
    """Filesystem usage sensor exposes the percent unit documented in README."""
    from homeassistant.const import UnitOfRatio

    sensors = _descriptions_by_key()
    assert (
        sensors["sys-fs-use-percent"].native_unit_of_measurement
        == UnitOfRatio.PERCENTAGE
    )


def test_battery_and_dcdc_entity_builders_cover_indices():
    """Indexed sensors are created per supported index with unique keys."""
    from unittest.mock import MagicMock

    from custom_components.e3dc_rscp.sensor import (
        _build_battery_extended_sensors,
        _build_dcdc_sensors,
    )

    coordinator = MagicMock()
    coordinator.create_battery_devices = True
    coordinator.dcdc_indices = [0, 1]
    coordinator.battery_indices = [0, 2]
    coordinator.capability_set = {
        "dcdc:0",
        "dcdc:1",
        "battery_cells:0",
        "battery_cells:2",
    }
    coordinator.has_capability.side_effect = lambda name: (
        name in coordinator.capability_set
    )
    coordinator.battery_packs = []

    dcdc = _build_dcdc_sensors(coordinator, "uid")
    assert {e.entity_description.key for e in dcdc} >= {
        "dcdc-0-u-bat",
        "dcdc-1-u-bat",
        "dcdc-1-p-dcl",
    }
    assert all(
        e.entity_description.entity_registry_enabled_default is False for e in dcdc
    )

    battery = _build_battery_extended_sensors(coordinator, "uid")
    assert {e.entity_description.key for e in battery} == {
        "bat-0-max-cell-voltage",
        "bat-0-min-cell-voltage",
        "bat-2-max-cell-voltage",
        "bat-2-min-cell-voltage",
    }
    assert all(
        e.entity_description.entity_registry_enabled_default is False for e in battery
    )


def test_translations_cover_dcdc_and_battery_entities():
    """DCDC and battery entity translation keys exist in all translation files."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    keys = [
        "dcdc-u-bat",
        "dcdc-u-dcl",
        "dcdc-i-bat",
        "dcdc-i-dcl",
        "dcdc-p-bat",
        "dcdc-p-dcl",
        "bat-max-cell-voltage",
        "bat-min-cell-voltage",
    ]
    for path in files:
        sensor_translations = json.loads(path.read_text())["entity"]["sensor"]
        for key in keys:
            assert key in sensor_translations, (path, key)


def test_battery_entities_not_created_without_battery_devices_option():
    """Battery cell sensors are not created unless battery devices are enabled."""
    from unittest.mock import MagicMock

    from custom_components.e3dc_rscp.sensor import _build_battery_extended_sensors

    coordinator = MagicMock()
    coordinator.create_battery_devices = False
    coordinator.battery_indices = [0]
    coordinator.has_capability.return_value = True
    coordinator.battery_packs = []
    assert _build_battery_extended_sensors(coordinator, "uid") == []


def test_pvi_entity_builders_cover_indices():
    """PVI sensors and binary sensors are created per supported inverter."""
    from unittest.mock import MagicMock

    from custom_components.e3dc_rscp.binary_sensor import _build_pvi_binary_sensors
    from custom_components.e3dc_rscp.sensor import _build_pvi_extended_sensors

    coordinator = MagicMock()
    coordinator.pvi_indices = [0, 2]
    coordinator.capability_set = {"pvi_extended:0", "pvi_extended:2"}
    coordinator.has_capability.side_effect = lambda name: (
        name in coordinator.capability_set
    )

    sensors = _build_pvi_extended_sensors(coordinator, "uid")
    keys = {e.entity_description.key for e in sensors}
    assert "pvi-2-apparent-l1" in keys
    assert "pvi-2-ac-energy-l3" in keys
    assert all(
        e.entity_description.entity_registry_enabled_default is False for e in sensors
    )
    assert all("_" not in key for key in keys)

    binary = _build_pvi_binary_sensors(coordinator, "uid")
    assert {e.entity_description.key for e in binary} == {
        "pvi-0-on-grid",
        "pvi-2-on-grid",
    }
    assert all(
        e.entity_description.entity_registry_enabled_default is False for e in binary
    )


def test_translations_cover_pvi_entities():
    """PVI entity translation keys exist in all translation files."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    sensor_keys = [
        "pvi-apparent-power-l1",
        "pvi-apparent-power-l2",
        "pvi-apparent-power-l3",
        "pvi-ac-energy-l1",
        "pvi-ac-energy-l2",
        "pvi-ac-energy-l3",
    ]
    for path in files:
        data = json.loads(path.read_text())
        for key in sensor_keys:
            assert key in data["entity"]["sensor"], (path, key)
        assert "pvi-on-grid" in data["entity"]["binary_sensor"]


def test_ems_entities_disabled_and_translated():
    """EMS monitoring entities are disabled by default and translated."""
    sensors = _descriptions_by_key()
    for key in (
        "ems-used-charge-limit",
        "ems-used-discharge-limit",
        "ems-max-fuse-power",
        "ems-connected-power",
        "ems-ep-delay",
    ):
        assert sensors[key].entity_registry_enabled_default is False, key
        assert "_" not in key
    binary = {
        description.key: description
        for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
    }
    assert "ems-generator-state" not in binary

    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    for path in files:
        data = json.loads(path.read_text())
        for key in sensors:
            if key.startswith("ems-"):
                assert key in data["entity"]["sensor"], (path, key)
    en = json.loads((TRANSLATIONS_DIR / "en.json").read_text())
    de = json.loads((TRANSLATIONS_DIR / "de.json").read_text())
    assert (
        en["entity"]["sensor"]["ems-connected-power"]["name"]
        == "Agreed connection power"
    )
    assert (
        de["entity"]["sensor"]["ems-connected-power"]["name"]
        == "Vereinbarte Anschlusswirkleistung"
    )


def test_wallbox_optional_sensors_are_per_wallbox_and_disabled():
    """Wallbox diagnostics and phases are created only for supported wallboxes."""
    from unittest.mock import MagicMock

    from custom_components.e3dc_rscp.sensor import _build_wallbox_optional_sensors

    wallbox0 = {"index": 0, "key": "wb0", "deviceInfo": MagicMock()}
    wallbox1 = {"index": 1, "key": "wb1", "deviceInfo": MagicMock()}
    coordinator = MagicMock()
    coordinator.has_wallbox_capability.side_effect = lambda idx, name: (
        idx == 0 and name in ("wallbox_diag", "wallbox_phases")
    )

    sensors0 = _build_wallbox_optional_sensors(coordinator, wallbox0, "wb0")
    keys0 = {e.entity_description.key for e in sensors0}
    assert keys0 == {
        "wb0-diag-errors",
        "wb0-diag-warnings",
        "wb0-diag-temp-1",
        "wb0-diag-temp-2",
        "wb0-power-l1",
        "wb0-power-l2",
        "wb0-power-l3",
        "wb0-energy-l1",
        "wb0-energy-l2",
        "wb0-energy-l3",
        "wb0-active-phases",
    }
    assert all(
        e.entity_description.entity_registry_enabled_default is False for e in sensors0
    )
    assert all("_" not in key for key in keys0)

    sensors1 = _build_wallbox_optional_sensors(coordinator, wallbox1, "wb1")
    assert sensors1 == []


def test_translations_cover_wallbox_entities():
    """Wallbox diagnostic and phase translation keys exist everywhere."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    keys = [
        "wallbox-diag-errors",
        "wallbox-diag-warnings",
        "wallbox-diag-temp-1",
        "wallbox-diag-temp-2",
        "wallbox-power-phase",
        "wallbox-energy-phase",
        "wallbox-active-phases",
    ]
    for path in files:
        sensor_translations = json.loads(path.read_text())["entity"]["sensor"]
        for key in keys:
            assert key in sensor_translations, (path, key)


def test_all_new_monitoring_entities_disabled_by_default():
    """Every static monitoring entity added by the split PRs is disabled."""
    new_sensor_keys = {
        "sys-fs-use-percent",
        "sys-fs-size",
        "sys-ip-address",
        "sys-update-status",
        "ems-remaining-charge-power",
        "ems-remaining-discharge-power",
        "ems-used-charge-limit",
        "ems-used-discharge-limit",
        "ems-ep-reserve",
        "ems-peak-shaving-power",
        "ems-max-fuse-power",
        "ems-connected-power",
        "ems-ep-delay",
    }
    sensors = _descriptions_by_key()
    for key in new_sensor_keys:
        assert sensors[key].entity_registry_enabled_default is False, key
        assert "_" not in key, key
    binary = {
        description.key: description
        for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
    }
    for key in (
        "sys-server-online",
        "sys-system-rebooting",
        "ems-generator-state",
    ):
        assert binary[key].entity_registry_enabled_default is False, key
        assert "_" not in key, key

    for template in sensor_platform.PVI_SENSOR_DESCRIPTION_TEMPLATES:
        assert template.entity_registry_enabled_default is False
        assert "_" not in template.key
    for template in sensor_platform.DCDC_SENSOR_DESCRIPTION_TEMPLATES:
        assert template.entity_registry_enabled_default is False
        assert "_" not in template.key
    for _, template in sensor_platform.BATTERY_EXTENDED_SENSOR_DESCRIPTIONS:
        assert template.entity_registry_enabled_default is False
        assert "_" not in template.key


def test_no_registry_cleanup_based_on_capabilities():
    """Capability probing must never remove entity registry entries."""
    init_source = Path("custom_components/e3dc_rscp/__init__.py").read_text()
    assert "_REMOVED_ENTITY_KEYS_BY_DOMAIN" not in init_source
    assert "_async_cleanup_removed_definitions" not in init_source
    assert "async_detect_wallbox_capabilities" in init_source


def test_probe_does_not_reload_entry_or_match_error_text():
    """Probe classification uses RSCP error codes and never reloads the entry."""
    coordinator_source = Path("custom_components/e3dc_rscp/coordinator.py").read_text()
    proxy_source = Path("custom_components/e3dc_rscp/e3dc_proxy.py").read_text()
    assert "async_schedule_reload" not in coordinator_source
    assert '"E3DC not available"' not in coordinator_source
    # Error names are derived from the RscpError enum instead of hard-coded strings.
    assert "RscpError.RSCP_ERR_UNKNOWN_TAG.name" in proxy_source
    assert "RscpError.RSCP_ERR_NOT_HANDLED.name" in proxy_source
    assert "RscpError.RSCP_ERR_NOT_AVAILABLE.name" in proxy_source
