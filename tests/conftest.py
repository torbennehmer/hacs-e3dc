"""Shared pytest fixtures for the E3DC integration tests."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant import config_entries
from pytest_homeassistant.common import MockConfigEntry

from custom_components.e3dc_rscp import coordinator as coordinator_module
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
def coordinator(hass, config_entry, monkeypatch) -> E3DCCoordinator:
    """Return a coordinator with a mocked proxy object."""
    proxy = MagicMock()
    monkeypatch.setattr(coordinator_module, "E3DCProxy", lambda *args, **kwargs: proxy)
    token = config_entries.current_entry.set(config_entry)
    try:
        coord = coordinator_module.E3DCCoordinator(hass, config_entry)
    finally:
        config_entries.current_entry.reset(token)
    coord.data = coord._mydata
    return coord
