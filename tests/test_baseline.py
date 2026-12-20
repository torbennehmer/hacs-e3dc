"""Baseline tests for the E3DC integration."""

from __future__ import annotations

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
