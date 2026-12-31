"""Tests for wallbox RFID authorization and charging session support."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import struct
from unittest.mock import MagicMock

import pytest
from e3dc._rscpLib import rscpDecode
from e3dc._rscpTags import RscpTag, RscpType
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import sensor as sensor_platform
from custom_components.e3dc_rscp import switch as switch_platform
from custom_components.e3dc_rscp.const import CONF_RSCPKEY, DOMAIN
from custom_components.e3dc_rscp.coordinator import (
    _map_session_auth_type,
    _map_session_status,
    _session_duration_from_ms,
    _session_start_from_ms,
)
from custom_components.e3dc_rscp.e3dc_proxy import (
    E3DCFeatureUnsupportedError,
    E3DCProxy,
)

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
)

SESSION_SUFFIXES = (
    "session-card",
    "session-auth-type",
    "session-status",
    "session-energy",
    "session-start",
    "session-duration",
)


def _make_proxy() -> tuple[E3DCProxy, MagicMock]:
    proxy = E3DCProxy(
        MagicMock(),
        {
            "host": "127.0.0.1",
            "username": "user",
            "password": "password",
            CONF_RSCPKEY: "key",
            "port": 5033,
        },
    )
    e3dc = MagicMock()
    proxy.e3dc = e3dc
    return proxy, e3dc


def _register_wallbox_sensor(hass, coordinator, suffix: str, *, enabled: bool):
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        domain="sensor",
        platform="e3dc_rscp",
        unique_id=f"wb0_wb0-{suffix}",
        config_entry=coordinator.config_entry,
        disabled_by=None if enabled else er.RegistryEntryDisabler.INTEGRATION,
    )


class TestWallboxRfidProxy:
    """RSCP request construction and response parsing for RFID/session data."""

    def test_get_wallbox_auth_settings_uses_wallbox_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_AUTH_REQUIRED", "Bool", True),
                ("WB_RFID_READER_ENABLED", "Bool", False),
            ],
        )

        data = proxy.get_wallbox_auth_settings(1, retries=0)

        assert data == {
            "auth_required": True,
            "rfid_reader_enabled": False,
        }
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (
            RscpTag.WB_REQ_DATA,
            RscpType.Container,
            [
                (RscpTag.WB_INDEX, RscpType.UChar8, 1),
                (RscpTag.WB_REQ_AUTH_REQUIRED, RscpType.NoneType, None),
                (RscpTag.WB_REQ_RFID_READER_ENABLED, RscpType.NoneType, None),
            ],
        )
        assert e3dc.sendRequest.call_args.kwargs["retries"] == 0

    def test_get_wallbox_session_parses_session_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_SESSION",
            "Container",
            [
                ("WB_SESSION_STATUS", "UChar8", 3),
                ("WB_SESSION_AUTH_TYPE", "Char8", 1),
                ("WB_SESSION_AUTH_DATA", "CString", "A1B2C3D4"),
                ("WB_SESSION_CHARGED_ENERGY", "Double64", 1234.5),
                ("WB_SESSION_START_TIME", "Uint64", 1700000000000),
                ("WB_SESSION_ACTIVE_CHARGE_TIME", "Uint64", 3723000),
            ],
        )

        data = proxy.get_wallbox_session(2, retries=0)

        assert data == {
            "status": 3,
            "auth_type": 1,
            "auth_data": "A1B2C3D4",
            "charged_energy": 1234.5,
            "start_time": 1700000000000,
            "active_charge_time": 3723000,
        }
        assert e3dc.sendRequest.call_args.args[0] == (
            RscpTag.WB_REQ_SESSION,
            RscpType.UChar8,
            2,
        )

    def test_get_wallbox_session_sanitizes_embedded_errors(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_SESSION",
            "Container",
            [("WB_SESSION_AUTH_DATA", "CString", "RSCP_ERR_NOT_HANDLED")],
        )

        data = proxy.get_wallbox_session(1, retries=0)

        assert data["auth_data"] is None
        assert data["status"] is None

    def test_get_wallbox_session_falls_back_to_unscoped_index_zero(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.side_effect = [
            HomeAssistantError("indexed request rejected"),
            (
                "WB_SESSION",
                "Container",
                [("WB_SESSION_STATUS", "UChar8", 1)],
            ),
        ]

        data = proxy.get_wallbox_session(0, retries=0)

        assert data["status"] == 1
        assert e3dc.sendRequest.call_count == 2
        assert e3dc.sendRequest.call_args_list[0].args[0] == (
            RscpTag.WB_REQ_SESSION,
            RscpType.UChar8,
            0,
        )
        assert e3dc.sendRequest.call_args_list[1].args[0] == (
            RscpTag.WB_REQ_SESSION,
            RscpType.NoneType,
            None,
        )

    def test_get_wallbox_session_does_not_fall_back_for_other_indices(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.side_effect = HomeAssistantError("rejected")

        with pytest.raises(HomeAssistantError, match="rejected"):
            proxy.get_wallbox_session(1, retries=0)

        assert e3dc.sendRequest.call_count == 1

    def test_set_wallbox_auth_required_sends_bool_and_accepts_ack(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_INDEX", "UChar8", 1),
                ("WB_SET_AUTH_REQUIRED", "Bool", True),
            ],
        )

        proxy.set_wallbox_auth_required(False, 1)

        request = e3dc.sendRequest.call_args.args[0]
        assert request == (
            RscpTag.WB_REQ_DATA,
            RscpType.Container,
            [
                (RscpTag.WB_INDEX, RscpType.UChar8, 1),
                (RscpTag.WB_REQ_SET_AUTH_REQUIRED, RscpType.Bool, False),
            ],
        )

    def test_set_wallbox_rfid_reader_sends_bool_and_accepts_ack(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_INDEX", "UChar8", 1),
                ("WB_SET_RFID_READER_ENABLED", "Bool", True),
            ],
        )

        proxy.set_wallbox_rfid_reader_enabled(True, 1)

        request = e3dc.sendRequest.call_args.args[0]
        assert request == (
            RscpTag.WB_REQ_DATA,
            RscpType.Container,
            [
                (RscpTag.WB_INDEX, RscpType.UChar8, 1),
                (RscpTag.WB_REQ_SET_RFID_READER_ENABLED, RscpType.Bool, True),
            ],
        )

    @pytest.mark.parametrize(
        ("method", "response_tag", "enabled"),
        [
            ("set_wallbox_auth_required", "WB_SET_AUTH_REQUIRED", False),
            ("set_wallbox_auth_required", "WB_SET_AUTH_REQUIRED", True),
            ("set_wallbox_rfid_reader_enabled", "WB_SET_RFID_READER_ENABLED", False),
            ("set_wallbox_rfid_reader_enabled", "WB_SET_RFID_READER_ENABLED", True),
        ],
    )
    def test_rfid_setters_reject_false_acknowledgement(
        self, method, response_tag, enabled
    ):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_INDEX", "UChar8", 0), (response_tag, "Bool", False)],
        )

        with pytest.raises(HomeAssistantError, match="rejected command"):
            getattr(proxy, method)(enabled, 0)


def test_session_value_mapping_and_validation():
    """Session mappings ignore booleans and unknown values."""
    assert _map_session_status(0) == "charging"
    assert _map_session_status("3") == "waiting-for-authentication"
    assert _map_session_status(13) == "unknown"
    assert _map_session_status(99) == "unknown"
    assert _map_session_status(True) is None
    assert _map_session_status(None) is None

    assert _map_session_auth_type(1) == "rfid"
    assert _map_session_auth_type(3) == "ocpp"
    assert _map_session_auth_type(False) is None
    assert _map_session_auth_type(7) is None

    assert _session_start_from_ms(1700000000000) == datetime(
        2023, 11, 14, 22, 13, 20, tzinfo=UTC
    )
    assert _session_start_from_ms(0) is None
    assert _session_start_from_ms(True) is None
    assert _session_start_from_ms(float("nan")) is None

    assert _session_duration_from_ms(3723000) == 3723.0
    assert _session_duration_from_ms(0) == 0.0
    assert _session_duration_from_ms(-1) is None
    assert _session_duration_from_ms("1000") is None


@pytest.mark.asyncio
async def test_wallbox_rfid_and_session_capabilities(coordinator):
    """RFID settings and session support are probed per wallbox."""
    coordinator._wallboxes = [{"index": 0, "key": "wb0"}]
    for method in (
        "get_wallbox_diagnostics",
        "get_wallbox_phase_data",
        "get_wallbox_auto_phase_switch",
    ):
        getattr(coordinator.proxy, method).side_effect = E3DCFeatureUnsupportedError(
            "Feature not supported by E3DC"
        )
    coordinator.proxy.get_wallbox_auth_settings.return_value = {
        "auth_required": False,
        "rfid_reader_enabled": False,
    }
    coordinator.proxy.get_wallbox_session.return_value = {
        "status": None,
        "auth_type": None,
        "auth_data": None,
        "charged_energy": None,
        "start_time": None,
        "active_charge_time": None,
    }

    await coordinator.async_detect_wallbox_capabilities()

    assert coordinator.has_wallbox_capability(0, "wallbox_rfid") is True
    assert coordinator.has_wallbox_capability(0, "wallbox_session") is True


@pytest.mark.asyncio
async def test_wallbox_rfid_and_session_capabilities_unsupported(coordinator):
    """Unsupported RFID/session tags are reported as missing."""
    coordinator._wallboxes = [{"index": 0, "key": "wb0"}]
    for method in (
        "get_wallbox_diagnostics",
        "get_wallbox_phase_data",
        "get_wallbox_auto_phase_switch",
        "get_wallbox_auth_settings",
        "get_wallbox_session",
    ):
        getattr(coordinator.proxy, method).side_effect = E3DCFeatureUnsupportedError(
            "Feature not supported by E3DC"
        )

    await coordinator.async_detect_wallbox_capabilities()

    assert coordinator.has_wallbox_capability(0, "wallbox_rfid") is False
    assert coordinator.has_wallbox_capability(0, "wallbox_session") is False
    assert not coordinator._pending_wallbox_probes


@pytest.mark.asyncio
async def test_wallbox_session_polling_maps_values(coordinator, hass):
    """Enabled session sensors trigger the session poll and map its values."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {0: {"wallbox_session": True}}
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.proxy.get_wallbox_data.return_value = {}
    coordinator.proxy.get_wallbox_ems_settings.return_value = {
        "battery-before-car-mode": False,
        "battery-to-car-mode": False,
        "battery-wallbox-discharge-limit": 0,
        "wallbox-enforce-power-assignment": False,
    }
    coordinator.proxy.get_wallbox_session.return_value = {
        "status": 0,
        "auth_type": 1,
        "auth_data": "  A1B2C3D4  ",
        "charged_energy": 1234.5678,
        "start_time": 1700000000000,
        "active_charge_time": 3723000,
    }
    _register_wallbox_sensor(hass, coordinator, "session-card", enabled=True)

    await coordinator._load_and_process_wallbox_data(include_optional=False)

    coordinator.proxy.get_wallbox_session.assert_called_once_with(0)
    assert coordinator._mydata["wb0-session-card"] == "A1B2C3D4"
    assert coordinator._mydata["wb0-session-auth-type"] == "rfid"
    assert coordinator._mydata["wb0-session-status"] == "charging"
    assert coordinator._mydata["wb0-session-energy"] == 1234.568
    assert coordinator._mydata["wb0-session-start"] == datetime(
        2023, 11, 14, 22, 13, 20, tzinfo=UTC
    )
    assert coordinator._mydata["wb0-session-duration"] == 3723.0


@pytest.mark.asyncio
async def test_wallbox_session_polling_skips_disabled_entities(coordinator, hass):
    """Disabled session entities do not trigger RSCP polling."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {0: {"wallbox_session": True}}
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.proxy.get_wallbox_data.return_value = {}
    coordinator.proxy.get_wallbox_ems_settings.return_value = {
        "battery-before-car-mode": False,
        "battery-to-car-mode": False,
        "battery-wallbox-discharge-limit": 0,
        "wallbox-enforce-power-assignment": False,
    }
    for suffix in SESSION_SUFFIXES:
        _register_wallbox_sensor(hass, coordinator, suffix, enabled=False)

    await coordinator._load_and_process_wallbox_data(include_optional=False)

    coordinator.proxy.get_wallbox_session.assert_not_called()


@pytest.mark.asyncio
async def test_wallbox_rfid_settings_loader(coordinator):
    """Slow wallbox poll stores authorization and RFID reader states."""
    coordinator._wallbox_capabilities = {
        0: {"wallbox_auto_phase": False, "wallbox_rfid": True}
    }
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator.proxy.get_wallbox_auth_settings.return_value = {
        "auth_required": True,
        "rfid_reader_enabled": False,
    }

    await coordinator._load_and_process_wallbox_settings()

    assert coordinator.data["wb0-charge-authorization"] is True
    assert coordinator.data["wb0-rfid-reader"] is False


@pytest.mark.asyncio
async def test_wallbox_rfid_setters_update_data(coordinator):
    """Successful writes update the coordinator data for the switch state."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]

    await coordinator.async_set_wallbox_auth_required(True, 0)
    coordinator.proxy.set_wallbox_auth_required.assert_called_once_with(True, 0)
    assert coordinator.data["wb0-charge-authorization"] is True

    await coordinator.async_set_wallbox_rfid_reader_enabled(False, 0)
    coordinator.proxy.set_wallbox_rfid_reader_enabled.assert_called_once_with(False, 0)
    assert coordinator.data["wb0-rfid-reader"] is False


def test_wallbox_session_sensor_descriptions():
    """Session sensors are created only with the session capability."""
    wallbox = {"index": 0, "key": "wb0", "deviceInfo": MagicMock()}
    coordinator = MagicMock()
    coordinator.has_wallbox_capability.side_effect = lambda idx, name: (
        idx == 0 and name == "wallbox_session"
    )

    sensors = sensor_platform._build_wallbox_optional_sensors(
        coordinator, wallbox, "wb0"
    )

    by_key = {
        sensor.entity_description.key: sensor.entity_description for sensor in sensors
    }
    assert set(by_key) == {f"wb0-{suffix}" for suffix in SESSION_SUFFIXES}
    assert all(
        description.entity_registry_enabled_default is False
        for description in by_key.values()
    )
    assert by_key["wb0-session-status"].device_class == (
        sensor_platform.SensorDeviceClass.ENUM
    )
    assert by_key["wb0-session-energy"].device_class == (
        sensor_platform.SensorDeviceClass.ENERGY
    )
    assert by_key["wb0-session-start"].device_class == (
        sensor_platform.SensorDeviceClass.TIMESTAMP
    )
    assert by_key["wb0-session-duration"].device_class == (
        sensor_platform.SensorDeviceClass.DURATION
    )


@pytest.mark.asyncio
async def test_wallbox_rfid_switch_setup(hass, config_entry, coordinator):
    """RFID switches are created for capable wallboxes and disabled by default."""
    coordinator._capabilities = {}
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {0: {"wallbox_rfid": True}}
    hass.data.setdefault(DOMAIN, {})[config_entry.unique_id] = coordinator
    add_entities = MagicMock()

    await switch_platform.async_setup_entry(hass, config_entry, add_entities)

    entities = add_entities.call_args.args[0]
    by_key = {entity.entity_description.key: entity for entity in entities}
    assert by_key["wb0-charge-authorization"].entity_description.translation_key == (
        "wallbox-charge-authorization"
    )
    assert by_key["wb0-rfid-reader"].entity_description.translation_key == (
        "wallbox-rfid-reader"
    )
    assert (
        by_key[
            "wb0-charge-authorization"
        ].entity_description.entity_registry_enabled_default
        is False
    )
    assert (
        by_key["wb0-rfid-reader"].entity_description.entity_registry_enabled_default
        is False
    )


def test_unknown_session_tags_are_tolerated_by_decoder():
    """Unknown tags in newer wallbox responses no longer break decoding."""
    inner = struct.pack("<IBHB", 0x0E741046, RscpType.Bool.value, 1, 1) + struct.pack(
        "<IBHB", RscpTag.WB_SESSION_STATUS.value, RscpType.UChar8.value, 1, 13
    )
    raw = (
        struct.pack(
            "<IBH",
            RscpTag.WB_SESSION.value,
            RscpType.Container.value,
            len(inner),
        )
        + inner
    )

    decoded = rscpDecode(raw)[0]

    assert decoded[0] == "WB_SESSION"
    assert decoded[2][0][0] == "UNKNOWN_TAG_0x0E741046"
    assert decoded[2][0][2] is True
    assert decoded[2][1][0] == "WB_SESSION_STATUS"
    assert decoded[2][1][2] == 13


def test_wallbox_rfid_translations_present():
    """All new RFID/session translation keys exist in every translation file."""
    files = [
        Path("custom_components/e3dc_rscp/strings.json"),
        TRANSLATIONS_DIR / "en.json",
        TRANSLATIONS_DIR / "de.json",
    ]
    sensor_keys = [f"wallbox-{suffix}" for suffix in SESSION_SUFFIXES]
    switch_keys = ["wallbox-charge-authorization", "wallbox-rfid-reader"]
    for path in files:
        data = json.loads(path.read_text())
        for key in sensor_keys:
            assert key in data["entity"]["sensor"], (path, key)
        for key in switch_keys:
            assert key in data["entity"]["switch"], (path, key)
