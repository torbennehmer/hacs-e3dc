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
