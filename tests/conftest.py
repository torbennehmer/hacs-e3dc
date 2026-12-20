"""Shared pytest fixtures for the E3DC integration tests."""

from __future__ import annotations

from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.e3dc_rscp.const import CONF_RSCPKEY, DOMAIN
from custom_components.e3dc_rscp.coordinator import E3DCCoordinator


@pytest.fixture
def config_entry(hass) -> MockConfigEntry:
    """Return a config entry registered in Home Assistant."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-e3dc-uid",
        data={
            "host": "127.0.0.1",
            "username": "user",
            "password": "password",
            CONF_RSCPKEY: "key",
            "port": 5033,
            "farmcontroller": False,
        },
        options={"scan_interval": 10},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def coordinator(hass, config_entry) -> E3DCCoordinator:
    """Return a coordinator with a mocked proxy object."""
    coord = E3DCCoordinator(hass, config_entry)
    coord.config_entry = config_entry
    coord.proxy = MagicMock()
    coord.data = coord._mydata
    return coord
