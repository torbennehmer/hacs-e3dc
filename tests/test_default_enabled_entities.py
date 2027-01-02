"""Tests for enabling entities that are now on by default."""

from __future__ import annotations

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp import _async_enable_default_plant_entities
from custom_components.e3dc_rscp.const import DOMAIN

ENTITIES = [
    ("grid-netchange", "grid-netchange"),
    ("battery-netchange", "battery-netchange"),
    ("system-saved-errors", "system-saved-errors"),
    ("bat-0-max-cell-voltage", "bat-max-cell-voltage"),
    ("bat-0-min-cell-voltage", "bat-min-cell-voltage"),
    ("ems-used-charge-limit", "ems-used-charge-limit"),
]


async def _disabled_by_after_setup(hass, config_entry, key, translation_key, before):
    """Register a disabled sensor, run the enable step and return the result."""
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{config_entry.unique_id}_{key}",
        config_entry=config_entry,
        translation_key=translation_key,
        disabled_by=before,
    ).entity_id

    await _async_enable_default_plant_entities(hass, config_entry)

    entity_entry = ent_reg.async_get(entity_id)
    assert entity_entry is not None
    return entity_entry.disabled_by


@pytest.mark.parametrize(("key", "translation_key"), ENTITIES)
async def test_integration_disabled_entity_is_enabled(
    hass, config_entry, key, translation_key
):
    """Entities disabled by the old default are enabled on existing installs."""
    assert (
        await _disabled_by_after_setup(
            hass,
            config_entry,
            key,
            translation_key,
            er.RegistryEntryDisabler.INTEGRATION,
        )
        is None
    )


@pytest.mark.parametrize(("key", "translation_key"), ENTITIES)
async def test_user_disabled_entity_stays_disabled(
    hass, config_entry, key, translation_key
):
    """Entities disabled by the user are left alone."""
    assert (
        await _disabled_by_after_setup(
            hass, config_entry, key, translation_key, er.RegistryEntryDisabler.USER
        )
        is er.RegistryEntryDisabler.USER
    )


async def test_other_integration_disabled_entity_stays_disabled(hass, config_entry):
    """Entities that are still off by default are not enabled."""
    assert (
        await _disabled_by_after_setup(
            hass,
            config_entry,
            "ems-used-discharge-limit",
            "ems-used-discharge-limit",
            er.RegistryEntryDisabler.INTEGRATION,
        )
        is er.RegistryEntryDisabler.INTEGRATION
    )
