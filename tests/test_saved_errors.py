"""Tests for the saved error history."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag, RscpType
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp.const import DOMAIN
from custom_components.e3dc_rscp.e3dc_proxy import (
    E3DCFeatureUnsupportedError,
    E3DCProxy,
)
from custom_components.e3dc_rscp.sensor import _capability_allows

KEY = "system-saved-errors"
ERROR = {
    "msg": "0x40000000: Netz L3Min",
    "code": 1,
    "time": 1788107640000,
    "source": "E12",
    "type": 2,
    "cleared": True,
}
HISTORY = {"count": 1, "errors": [ERROR]}


async def _noop(*args, **kwargs) -> None:
    """Replace the loaders that are not under test."""


@pytest.fixture
def poll(hass, coordinator, monkeypatch):
    """Return a coordinator that only polls the saved error history."""
    for name in dir(coordinator):
        if name.startswith("_load_and_process_") and "saved_errors" not in name:
            monkeypatch.setattr(coordinator, name, _noop)
    coordinator._capabilities["saved_errors"] = True
    coordinator.proxy.get_saved_errors.return_value = HISTORY
    return coordinator


def _register_sensor(hass, coordinator, disabled_by=None) -> None:
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{coordinator.uid}_{KEY}",
        config_entry=coordinator.config_entry,
        disabled_by=disabled_by,
    )


def test_proxy_parses_rows():
    """Every history row becomes one entry."""
    row = (
        RscpTag.EH_PARAM_ROW.name,
        RscpType.Container.name,
        [
            (RscpTag.EH_PARAM_ROW_MSG.name, RscpType.CString.name, ERROR["msg"]),
            (RscpTag.EH_PARAM_ROW_CODE.name, RscpType.Int32.name, ERROR["code"]),
            (RscpTag.EH_PARAM_ROW_TIME.name, RscpType.Uint64.name, ERROR["time"]),
            (RscpTag.EH_PARAM_ROW_ERR_SRC.name, RscpType.CString.name, "E12"),
            (RscpTag.EH_PARAM_ROW_TYPE.name, RscpType.Int32.name, ERROR["type"]),
            (RscpTag.EH_PARAM_ROW_CLEARED.name, RscpType.Bool.name, True),
        ],
    )
    proxy = object.__new__(E3DCProxy)
    proxy.e3dc = MagicMock()
    proxy.e3dc.sendRequest.return_value = (
        "EH_GET_SAVED_ERRORS",
        RscpType.Container.name,
        [row],
    )

    assert proxy.get_saved_errors() == HISTORY


@pytest.mark.parametrize("history", [HISTORY, {"count": 0, "errors": []}])
async def test_supported_unit_gets_sensor_with_value(coordinator, history):
    """The probe result is kept, an empty history counts as supported."""
    coordinator.proxy.get_saved_errors.return_value = history

    await coordinator._async_detect_capabilities()

    coordinator.proxy.get_saved_errors.assert_called_once_with(retries=0)
    assert _capability_allows(coordinator, KEY) is True
    assert coordinator._mydata[KEY] == history["count"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (E3DCFeatureUnsupportedError("not supported"), False),
        (ConfigEntryAuthFailed("access denied"), None),
    ],
)
async def test_rejecting_unit_gets_no_sensor(coordinator, error, expected):
    """Setup survives a rejected request and creates no sensor."""
    coordinator.proxy.get_saved_errors.side_effect = error

    await coordinator._async_detect_capabilities()

    assert coordinator.capabilities["saved_errors"] is expected
    assert _capability_allows(coordinator, KEY) is False


async def test_history_is_polled_every_five_minutes(hass, poll, monkeypatch):
    """An enabled sensor is refreshed at the slow interval."""
    now = 1000.0
    monkeypatch.setattr("custom_components.e3dc_rscp.coordinator.time", lambda: now)
    _register_sensor(hass, poll)

    await poll._async_update_data()
    now += 290
    await poll._async_update_data()
    assert poll.proxy.get_saved_errors.call_count == 1

    now += 10
    await poll._async_update_data()
    assert poll.proxy.get_saved_errors.call_count == 2


async def test_disabled_sensor_is_not_polled(hass, poll):
    """No request is sent while the sensor is disabled."""
    _register_sensor(hass, poll, er.RegistryEntryDisabler.INTEGRATION)

    await poll._async_update_data()

    poll.proxy.get_saved_errors.assert_not_called()


async def test_unsupported_history_is_not_polled(hass, poll):
    """No request is sent if the unit does not support the history."""
    _register_sensor(hass, poll)
    poll._capabilities["saved_errors"] = False

    await poll._async_update_data()

    poll.proxy.get_saved_errors.assert_not_called()


async def test_failed_poll_keeps_history_and_warns_once(coordinator, caplog):
    """Repeated failures keep the old data and log a single warning."""
    coordinator._process_saved_errors(HISTORY)
    coordinator.proxy.get_saved_errors.side_effect = HomeAssistantError("failed")

    await coordinator._load_and_process_saved_errors()
    await coordinator._load_and_process_saved_errors()

    assert coordinator._mydata[KEY] == 1
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
