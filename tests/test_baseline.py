"""Baseline tests for the E3DC integration."""

from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.e3dc_rscp import binary_sensor as binary_sensor_platform
from custom_components.e3dc_rscp import sensor as sensor_platform
from custom_components.e3dc_rscp.const import DOMAIN


def test_domain_is_expected():
    """The integration domain stays stable."""
    assert DOMAIN == "e3dc_rscp"


def test_existing_entity_keys_are_kebab_case():
    """Entity keys use kebab-case because they end up in unique IDs."""
    keys = [description.key for description in sensor_platform.SENSOR_DESCRIPTIONS] + [
        description.key for description in binary_sensor_platform.SENSOR_DESCRIPTIONS
    ]
    assert keys
    for key in keys:
        assert "_" not in key, key


def test_coordinator_fixture_shares_mocked_proxy(coordinator, config_entry):
    """The mocked proxy is created before the coordinator and battery manager."""
    assert isinstance(coordinator.proxy, MagicMock)
    assert coordinator.battery_manager.proxy is coordinator.proxy
    assert coordinator.config_entry is config_entry
