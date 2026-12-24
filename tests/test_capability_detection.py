"""Tests for capability probing, retries and value validation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import coordinator as coordinator_module
from custom_components.e3dc_rscp.coordinator import _capability_value_valid
from custom_components.e3dc_rscp.e3dc_proxy import E3DCFeatureUnsupportedError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, True),
        (0, True),
        (1, True),
        (42.5, True),
        (-10, True),
        (float("inf"), False),
        (float("-inf"), False),
        (float("nan"), False),
        (2.8e-43, False),
        (None, False),
        ("", False),
        ("   ", False),
        ("IDLE", True),
        ("RSCP_ERR_NOT_HANDLED", False),
        ("RSCP_ERR_UNKNOWN_TAG", False),
        ({}, False),
        ({"a": 1}, True),
        ({"a": 2.8e-43}, False),
        ({"a": None, "b": 5}, True),
        (None, False),
    ],
)
def test_value_validation(value, expected):
    """Placeholder, invalid and real values are classified correctly."""
    assert _capability_value_valid(value) is expected


def _supported_system_probes(coordinator):
    proxy = coordinator.proxy
    proxy.get_fs_usage.return_value = {"fs_use_percent": 32, "fs_size": 100}
    proxy.get_network_info.return_value = {"ip_address": "192.168.1.10"}
    proxy.get_server_online_status.return_value = {"server_online": True}
    proxy.get_update_status.return_value = 0
    proxy.get_emergency_power_reserve.return_value = {
        "energy": 5907.0,
        "max-energy": 11813.51,
    }


@pytest.mark.asyncio
async def test_supported_probes_are_cached(coordinator):
    """Supported probes are cached as True."""
    _supported_system_probes(coordinator)

    await coordinator._async_detect_capabilities()

    for capability in (
        "sys_fs_usage",
        "sys_network",
        "sys_server",
        "sys_update",
        "emergency_power_reserve",
        "dcdc:0",
    ):
        assert coordinator.capabilities[capability] is True
    assert coordinator.has_capability("sys_network") is True


@pytest.mark.asyncio
async def test_unsupported_probe_is_definitive(coordinator):
    """A definitive unsupported answer is cached as False without retries."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = E3DCFeatureUnsupportedError(
        "Feature not supported by E3DC"
    )

    await coordinator._async_detect_capabilities()

    assert coordinator.capabilities["sys_fs_usage"] is False
    assert "sys_fs_usage" not in coordinator._pending_capability_probes


@pytest.mark.asyncio
async def test_transient_probe_retries_are_capped_without_reload(
    coordinator, monkeypatch
):
    """Transient failures are retried a bounded number of times, never reloading."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = HomeAssistantError(
        "Communication Failure: Failed to send data"
    )
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator._async_detect_capabilities()
    assert coordinator.capabilities["sys_fs_usage"] is None
    assert coordinator.proxy.get_fs_usage.call_count == 1

    for _ in range(coordinator_module._MAX_CAPABILITY_RETRIES + 2):
        coordinator._capability_retry_ready_at = 0
        await coordinator._async_retry_unknown_capabilities()

    assert coordinator.proxy.get_fs_usage.call_count == (
        1 + coordinator_module._MAX_CAPABILITY_RETRIES
    )
    assert "sys_fs_usage" not in coordinator._pending_capability_probes
    reload.assert_not_called()


@pytest.mark.asyncio
async def test_late_resolved_probe_does_not_reload(coordinator):
    """A probe resolving later does not trigger a full entry reload."""
    _supported_system_probes(coordinator)
    coordinator.proxy.get_fs_usage.side_effect = [
        HomeAssistantError("transient"),
        {"fs_use_percent": 12},
    ]
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator._async_detect_capabilities()
    coordinator._capability_retry_ready_at = 0
    await coordinator._async_retry_unknown_capabilities()

    assert coordinator.capabilities["sys_fs_usage"] is True
    reload.assert_not_called()


@pytest.mark.asyncio
async def test_static_network_info_reuses_probe_result(coordinator):
    """Network information is read once and reused after the probe."""
    _supported_system_probes(coordinator)
    await coordinator._async_detect_capabilities()

    await coordinator._load_static_system_info()

    assert coordinator._mydata["sys-ip-address"] == "192.168.1.10"
    assert coordinator.proxy.get_network_info.call_count == 1


@pytest.mark.asyncio
async def test_system_loaders_skip_unsupported_capabilities(coordinator):
    """Unsupported system features do not issue RSCP polling requests."""
    coordinator._capabilities.update(
        {"sys_server": False, "sys_fs_usage": False, "sys_update": False}
    )
    await coordinator._load_and_process_system_info_extended(
        include_server=True, include_slow=True
    )
    coordinator.proxy.get_server_online_status.assert_not_called()
    coordinator.proxy.get_fs_usage.assert_not_called()
    coordinator.proxy.get_update_status.assert_not_called()


def _set_battery_devices(coordinator, enabled: bool):
    coordinator.hass.config_entries.async_update_entry(
        coordinator.config_entry,
        options={
            **coordinator.config_entry.options,
            "create_battery_devices": enabled,
        },
    )


def _register_hub_entity(hass, coordinator, domain, key, *, enabled: bool):
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    return ent_reg.async_get_or_create(
        domain=domain,
        platform="e3dc_rscp",
        unique_id=f"{coordinator.uid}_{key}",
        config_entry=coordinator.config_entry,
        disabled_by=None if enabled else er.RegistryEntryDisabler.INTEGRATION,
    )


def _register_system_entity(hass, coordinator, key, *, enabled: bool):
    domain = (
        "binary_sensor"
        if key in ("sys-server-online", "sys-system-rebooting")
        else "sensor"
    )
    return _register_hub_entity(hass, coordinator, domain, key, enabled=enabled)


@pytest.mark.asyncio
async def test_system_loaders_skip_when_entities_disabled(coordinator, hass):
    """Disabled system entities do not trigger RSCP polling."""
    coordinator._capabilities.update(
        {"sys_server": True, "sys_fs_usage": True, "sys_update": True}
    )
    for key in (
        "sys-server-online",
        "sys-system-rebooting",
        "sys-fs-use-percent",
        "sys-fs-size",
        "sys-update-status",
    ):
        _register_system_entity(hass, coordinator, key, enabled=False)

    await coordinator._load_and_process_system_info_extended(
        include_server=True, include_slow=True
    )

    coordinator.proxy.get_server_online_status.assert_not_called()
    coordinator.proxy.get_fs_usage.assert_not_called()
    coordinator.proxy.get_update_status.assert_not_called()


@pytest.mark.asyncio
async def test_system_loaders_poll_enabled_entities_only(coordinator, hass):
    """Only enabled system features issue RSCP polling requests."""
    coordinator._capabilities.update(
        {"sys_server": True, "sys_fs_usage": True, "sys_update": True}
    )
    _register_system_entity(hass, coordinator, "sys-fs-use-percent", enabled=True)
    _register_system_entity(hass, coordinator, "sys-update-status", enabled=False)
    _register_system_entity(hass, coordinator, "sys-server-online", enabled=False)
    coordinator.proxy.get_fs_usage.return_value = {"fs_use_percent": 32}

    await coordinator._load_and_process_system_info_extended(
        include_server=True, include_slow=True
    )

    coordinator.proxy.get_fs_usage.assert_called_once()
    coordinator.proxy.get_update_status.assert_not_called()
    coordinator.proxy.get_server_online_status.assert_not_called()


@pytest.mark.asyncio
async def test_multiple_battery_and_dcdc_indices(coordinator, hass):
    """Every discovered battery and DCDC index is probed and polled."""
    _set_battery_devices(coordinator, True)
    _supported_system_probes(coordinator)
    proxy = coordinator.proxy
    proxy.get_batteries.return_value = [{"index": 0}, {"index": 2}]
    proxy.get_battery_cell_voltage_range.side_effect = lambda idx, **kwargs: {
        "max_cell_voltage": 3.6 + idx * 0.1,
        "min_cell_voltage": 3.4 + idx * 0.1,
    }
    proxy.get_dcdc_count.return_value = 2
    proxy.get_dcdc_data.side_effect = lambda idx, **kwargs: {
        "u_bat": 50 + idx,
    }

    await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == [0, 2]
    assert coordinator.dcdc_indices == [0, 1]
    assert coordinator.has_capability("battery_cells:0")
    assert coordinator.has_capability("battery_cells:2")
    assert coordinator.has_capability("dcdc:0")
    assert coordinator.has_capability("dcdc:1")
    proxy.get_battery_cell_voltage_range.assert_any_call(0, retries=0)
    proxy.get_battery_cell_voltage_range.assert_any_call(2, retries=0)
    proxy.get_dcdc_data.assert_any_call(1, retries=0)

    for key in (
        "bat-0-max-cell-voltage",
        "bat-0-min-cell-voltage",
        "bat-2-max-cell-voltage",
        "bat-2-min-cell-voltage",
    ):
        _register_hub_entity(hass, coordinator, "sensor", key, enabled=True)
    for idx in (0, 1):
        _register_hub_entity(
            hass, coordinator, "sensor", f"dcdc-{idx}-u-bat", enabled=True
        )

    await coordinator._load_and_process_battery_extended(include_cells=True)
    await coordinator._load_and_process_dcdc_data()
    assert coordinator._mydata["bat-0-max-cell-voltage"] == 3.6
    assert coordinator._mydata["bat-2-min-cell-voltage"] == 3.6
    assert coordinator._mydata["dcdc-1-u-bat"] == 51
    proxy.get_dcdc_data.assert_any_call(1)
    proxy.get_battery_cell_voltage_range.assert_any_call(2)


@pytest.mark.asyncio
async def test_battery_and_dcdc_loaders_skip_without_capability(coordinator):
    """Unsupported per-index capabilities skip polling entirely."""
    _set_battery_devices(coordinator, True)
    coordinator._battery_indices = [0]
    coordinator._dcdc_indices = [0]
    coordinator._capabilities.update({"battery_cells:0": False, "dcdc:0": False})
    await coordinator._load_and_process_battery_extended(include_cells=True)
    await coordinator._load_and_process_dcdc_data()
    coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()
    coordinator.proxy.get_dcdc_data.assert_not_called()


@pytest.mark.asyncio
async def test_battery_requests_skipped_when_battery_devices_disabled(coordinator):
    """Default installs without battery devices do not probe or poll batteries."""
    _supported_system_probes(coordinator)
    _set_battery_devices(coordinator, False)
    coordinator.proxy.get_batteries.return_value = [{"index": 0}]

    await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == []
    assert not coordinator.has_capability("battery_cells:0")
    coordinator.proxy.get_batteries.assert_not_called()
    coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()

    coordinator._battery_indices = [0]
    coordinator._capabilities.update({"battery_cells:0": True})
    await coordinator._load_and_process_battery_extended(include_cells=True)
    coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()


@pytest.mark.asyncio
async def test_dcdc_and_battery_skip_disabled_entities(coordinator, hass):
    """Disabled DCDC/battery entities do not cause RSCP polling traffic."""
    _set_battery_devices(coordinator, True)
    coordinator._dcdc_indices = [0]
    coordinator._battery_indices = [0]
    coordinator._capabilities.update(
        {
            "dcdc:0": True,
            "battery_cells:0": True,
        }
    )
    for key in (
        "dcdc-0-u-bat",
        "bat-0-max-cell-voltage",
        "bat-0-min-cell-voltage",
    ):
        _register_hub_entity(hass, coordinator, "sensor", key, enabled=False)

    await coordinator._load_and_process_dcdc_data()
    await coordinator._load_and_process_battery_extended(include_cells=True)

    coordinator.proxy.get_dcdc_data.assert_not_called()
    coordinator.proxy.get_battery_cell_voltage_range.assert_not_called()


def _make_proxy():
    from unittest.mock import MagicMock

    from custom_components.e3dc_rscp.const import CONF_RSCPKEY
    from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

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


def test_dcdc_container_error_strings_become_none():
    """RSCP error strings are sanitized to None in DCDC responses."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequest.return_value = (
        "DCDC_REQ_DATA",
        "Container",
        [
            ("DCDC_U_BAT", "Float32", "RSCP_ERR_NOT_HANDLED"),
            ("DCDC_U_DCL", "Float32", 380.0),
            ("DCDC_I_BAT", "Float32", "RSCP_ERR_UNKNOWN_TAG"),
            ("DCDC_I_DCL", "Float32", 0.8),
            ("DCDC_P_BAT", "Float32", "RSCP_ERR_NOT_HANDLED"),
            ("DCDC_P_DCL", "Float32", 304.0),
        ],
    )

    data = proxy.get_dcdc_data(0, retries=0)

    assert data == {
        "u_bat": None,
        "u_dcl": 380.0,
        "i_bat": None,
        "i_dcl": 0.8,
        "p_bat": None,
        "p_dcl": 304.0,
    }


def test_battery_container_error_strings_become_none():
    """RSCP error strings are sanitized in battery responses too."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequest.return_value = (
        "BAT_REQ_DATA",
        "Container",
        [
            ("BAT_MAX_DCB_CELL_VOLTAGE", "Float32", "RSCP_ERR_NOT_HANDLED"),
            ("BAT_MIN_DCB_CELL_VOLTAGE", "Float32", 3.4),
        ],
    )
    cells = proxy.get_battery_cell_voltage_range(1, retries=0)
    assert cells == {"max_cell_voltage": None, "min_cell_voltage": 3.4}


@pytest.mark.asyncio
async def test_discovery_retries_and_recovers(coordinator, hass, caplog):
    """Transient discovery failures are retried before falling back."""
    _set_battery_devices(coordinator, True)
    _supported_system_probes(coordinator)
    proxy = coordinator.proxy
    proxy.get_batteries.side_effect = [
        HomeAssistantError("transient"),
        [{"index": 0}, {"index": 2}],
    ]
    proxy.get_dcdc_count.side_effect = [HomeAssistantError("transient"), 2]
    proxy.get_battery_cell_voltage_range.return_value = {
        "max_cell_voltage": 3.6,
        "min_cell_voltage": 3.4,
    }
    proxy.get_dcdc_data.return_value = {"u_bat": 50.0}

    await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == [0, 2]
    assert coordinator.dcdc_indices == [0, 1]
    assert proxy.get_batteries.call_count == 2
    assert proxy.get_dcdc_count.call_count == 2


@pytest.mark.asyncio
async def test_discovery_failure_warns_after_retries(coordinator, hass, caplog):
    """Persistent discovery failure falls back to index 0 with a warning."""
    _set_battery_devices(coordinator, True)
    _supported_system_probes(coordinator)
    proxy = coordinator.proxy
    proxy.get_batteries.side_effect = HomeAssistantError("battery discovery failed")
    proxy.get_dcdc_count.side_effect = HomeAssistantError("dcdc discovery failed")
    proxy.get_battery_cell_voltage_range.return_value = {"max_cell_voltage": 3.6}
    proxy.get_dcdc_data.return_value = {"u_bat": 50.0}

    with caplog.at_level("WARNING"):
        await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == [0]
    assert coordinator.dcdc_indices == [0]
    assert proxy.get_batteries.call_count == 3
    assert proxy.get_dcdc_count.call_count == 3
    assert "Reload the integration" in caplog.text


@pytest.mark.asyncio
async def test_discovery_unsupported_does_not_retry_or_warn(coordinator, hass, caplog):
    """Unsupported discovery requests fall back immediately without a warning."""
    _set_battery_devices(coordinator, True)
    _supported_system_probes(coordinator)
    proxy = coordinator.proxy
    proxy.get_batteries.side_effect = E3DCFeatureUnsupportedError(
        "battery discovery unsupported"
    )
    proxy.get_dcdc_count.side_effect = E3DCFeatureUnsupportedError(
        "dcdc discovery unsupported"
    )
    proxy.get_battery_cell_voltage_range.return_value = {"max_cell_voltage": 3.6}
    proxy.get_dcdc_data.return_value = {"u_bat": 50.0}

    with caplog.at_level("WARNING"):
        await coordinator._async_detect_capabilities()

    assert coordinator.battery_indices == [0]
    assert coordinator.dcdc_indices == [0]
    assert proxy.get_batteries.call_count == 1
    assert proxy.get_dcdc_count.call_count == 1
    assert "Reload the integration" not in caplog.text


async def test_multiple_pvi_indices_are_probed_and_polled(coordinator, hass):
    """Every discovered PVI is probed and receives its own data keys."""
    _supported_system_probes(coordinator)
    coordinator.proxy.e3dc_config = {"pvis": [{"index": 0}, {"index": 3}]}
    coordinator.proxy.get_pvi_on_grid.side_effect = lambda idx, **kwargs: {
        "on_grid": True,
        "last_error": "3 [00000000]",
    }
    coordinator.proxy.get_pvi_apparent_reactive_power.side_effect = (
        lambda idx, **kwargs: {
            "apparent-l1": 100.0 + idx,
            "reactive-l1": 10.0 + idx,
        }
    )
    coordinator.proxy.get_pvi_ac_energy_all.side_effect = lambda idx, **kwargs: {
        "energy-l1": 1000.0 + idx
    }

    await coordinator._async_detect_capabilities()

    assert coordinator.pvi_indices == [0, 3]
    assert coordinator.has_capability("pvi_extended:0")
    assert coordinator.has_capability("pvi_extended:3")
    coordinator.proxy.get_pvi_on_grid.assert_any_call(3, retries=0)
    for idx in (0, 3):
        for suffix in (
            "on-grid",
            "last-error",
            "apparent-l1",
            "reactive-l1",
            "ac-energy-l1",
        ):
            _register_hub_entity(
                hass,
                coordinator,
                "binary_sensor" if suffix == "on-grid" else "sensor",
                f"pvi-{idx}-{suffix}",
                enabled=True,
            )

    await coordinator._load_and_process_pvi_extended(
        include_power=True, include_energy=True
    )
    assert coordinator._mydata["pvi-3-on-grid"] is True
    assert coordinator._mydata["pvi-3-last-error"] == "ok"
    assert coordinator._mydata["pvi-3-apparent-l1"] == 103.0
    assert coordinator._mydata["pvi-3-ac-energy-l1"] == 1003.0
    assert coordinator._mydata["pvi-0-last-error-attributes"]["error_active"] is False


@pytest.mark.asyncio
async def test_pvi_extended_skipped_on_farm_controller(coordinator):
    """Farm controllers do not poll PVI extended data."""
    coordinator._isFarmController = True
    coordinator._pvi_indices = [0]
    coordinator._capabilities["pvi_extended:0"] = True
    await coordinator._load_and_process_pvi_extended(
        include_power=True, include_energy=True
    )
    coordinator.proxy.get_pvi_on_grid.assert_not_called()


@pytest.mark.asyncio
async def test_pvi_extended_skips_disabled_entities(coordinator, hass):
    """Disabled PVI entities do not trigger RSCP polling."""
    coordinator._pvi_indices = [0]
    coordinator._capabilities["pvi_extended:0"] = True
    for suffix in (
        "on-grid",
        "last-error",
        "apparent-l1",
        "reactive-l1",
        "ac-energy-l1",
    ):
        _register_hub_entity(
            hass,
            coordinator,
            "binary_sensor" if suffix == "on-grid" else "sensor",
            f"pvi-0-{suffix}",
            enabled=False,
        )

    await coordinator._load_and_process_pvi_extended(
        include_power=True, include_energy=True
    )

    coordinator.proxy.get_pvi_on_grid.assert_not_called()
    coordinator.proxy.get_pvi_apparent_reactive_power.assert_not_called()
    coordinator.proxy.get_pvi_ac_energy_all.assert_not_called()


@pytest.mark.asyncio
async def test_ems_loaders_skip_unsupported_and_load_supported(coordinator, hass):
    """EMS loaders are gated per capability and use kebab-case data keys."""
    coordinator._capabilities.update(
        {
            "ems_limits": False,
            "generator": False,
            "peak_shaving": False,
            "max_fuse_power": False,
            "connected_power": False,
            "ep_delay": False,
        }
    )
    await coordinator._load_and_process_ems_limits()
    await coordinator._load_and_process_generator_state()
    await coordinator._load_and_process_ems_extended()
    coordinator.proxy.get_used_charge_discharge_limits.assert_not_called()
    coordinator.proxy.get_generator_state.assert_not_called()

    coordinator._capabilities.update(
        {
            "ems_limits": True,
            "generator": True,
            "peak_shaving": True,
            "max_fuse_power": True,
            "connected_power": True,
            "ep_delay": True,
        }
    )
    coordinator.proxy.get_used_charge_discharge_limits.return_value = {
        "used-charge-limit": 1000,
        "used-discharge-limit": 900,
    }
    coordinator.proxy.get_generator_state.return_value = {"generator_state": 1}
    coordinator.proxy.get_peak_shaving_power.return_value = 5000
    coordinator.proxy.get_ep_delay.return_value = 10
    coordinator.proxy.get_max_fuse_power.return_value = 24150
    coordinator.proxy.get_connected_power.return_value = 7560
    for key in (
        "ems-used-charge-limit",
        "ems-used-discharge-limit",
        "ems-generator-state",
        "ems-peak-shaving-power",
        "ems-max-fuse-power",
        "ems-connected-power",
        "ems-ep-delay",
    ):
        _register_hub_entity(
            hass,
            coordinator,
            "binary_sensor" if key == "ems-generator-state" else "sensor",
            key,
            enabled=True,
        )

    await coordinator._load_and_process_ems_limits()
    await coordinator._load_and_process_generator_state()
    await coordinator._load_and_process_ems_extended()

    assert coordinator._mydata["ems-used-charge-limit"] == 1000
    assert coordinator._mydata["ems-generator-state"] is True
    assert coordinator._mydata["ems-connected-power"] == 7560


@pytest.mark.asyncio
async def test_ems_loaders_skip_disabled_entities(coordinator, hass):
    """Disabled EMS entities do not trigger RSCP polling."""
    coordinator._capabilities.update(
        {
            "ems_limits": True,
            "generator": True,
            "peak_shaving": True,
            "max_fuse_power": True,
            "connected_power": True,
            "ep_delay": True,
        }
    )
    for key in (
        "ems-used-charge-limit",
        "ems-used-discharge-limit",
        "ems-generator-state",
        "ems-peak-shaving-power",
        "ems-max-fuse-power",
        "ems-connected-power",
        "ems-ep-delay",
    ):
        _register_hub_entity(
            hass,
            coordinator,
            "binary_sensor" if key == "ems-generator-state" else "sensor",
            key,
            enabled=False,
        )

    await coordinator._load_and_process_ems_limits()
    await coordinator._load_and_process_generator_state()
    await coordinator._load_and_process_ems_extended()

    coordinator.proxy.get_used_charge_discharge_limits.assert_not_called()
    coordinator.proxy.get_generator_state.assert_not_called()
    coordinator.proxy.get_peak_shaving_power.assert_not_called()
    coordinator.proxy.get_max_fuse_power.assert_not_called()
    coordinator.proxy.get_connected_power.assert_not_called()
    coordinator.proxy.get_ep_delay.assert_not_called()


async def test_wallbox_capabilities_are_per_wallbox(coordinator):
    """Each wallbox gets its own capability flags."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0"},
        {"index": 1, "key": "wb1"},
    ]
    coordinator.proxy.get_wallbox_diagnostics.side_effect = lambda idx, **kwargs: (
        {"diag_errors": 0, "diag_warnings": 0, "diag_temp_1": 30.0}
        if idx == 0
        else (_ for _ in ()).throw(
            E3DCFeatureUnsupportedError("Feature not supported by E3DC")
        )
    )
    coordinator.proxy.get_wallbox_phase_data.side_effect = lambda idx, **kwargs: (
        {"power_l1": 100.0, "energy_l1": 1.2345}
        if idx == 1
        else (_ for _ in ()).throw(
            E3DCFeatureUnsupportedError("Feature not supported by E3DC")
        )
    )

    await coordinator.async_detect_wallbox_capabilities()

    assert coordinator.has_wallbox_capability(0, "wallbox_diag") is True
    assert coordinator.has_wallbox_capability(0, "wallbox_phases") is False
    assert coordinator.has_wallbox_capability(1, "wallbox_diag") is False
    assert coordinator.has_wallbox_capability(1, "wallbox_phases") is True


def _register_wallbox_entities(hass, coordinator, wallbox_key, suffixes, *, enabled):
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    for suffix in suffixes:
        ent_reg.async_get_or_create(
            domain="sensor",
            platform="e3dc_rscp",
            unique_id=f"{wallbox_key}_{wallbox_key}-{suffix}",
            config_entry=coordinator.config_entry,
            disabled_by=None if enabled else er.RegistryEntryDisabler.INTEGRATION,
        )


@pytest.mark.asyncio
async def test_wallbox_optional_polling_only_when_due(coordinator, hass):
    """Optional wallbox data is only requested on medium polls."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {
        0: {"wallbox_diag": True, "wallbox_phases": True}
    }
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.proxy.get_wallbox_data.return_value = {}
    coordinator.proxy.get_wallbox_ems_settings.return_value = {
        "battery-before-car-mode": False,
        "battery-to-car-mode": False,
        "battery-wallbox-discharge-limit": 0,
        "wallbox-enforce-power-assignment": False,
    }
    coordinator.proxy.get_wallbox_diagnostics.return_value = {
        "diag_errors": 0,
        "diag_warnings": 0,
        "diag_temp_1": 30.0,
        "diag_temp_2": 31.0,
    }
    coordinator.proxy.get_wallbox_phase_data.return_value = {
        "power_l1": 100.0,
        "energy_l1": 1.234,
        "active_phases": 7,
    }
    _register_wallbox_entities(
        hass,
        coordinator,
        "wb0",
        (
            "diag-errors",
            "diag-warnings",
            "diag-temp-1",
            "diag-temp-2",
            "power-l1",
            "energy-l1",
            "active-phases",
        ),
        enabled=True,
    )

    await coordinator._load_and_process_wallbox_data(include_optional=False)
    coordinator.proxy.get_wallbox_diagnostics.assert_not_called()
    coordinator.proxy.get_wallbox_phase_data.assert_not_called()

    await coordinator._load_and_process_wallbox_data(include_optional=True)
    assert coordinator._mydata["wb0-diag-temp-1"] == 30.0
    assert coordinator._mydata["wb0-power-l1"] == 100.0
    assert coordinator._mydata["wb0-energy-l1"] == 1.234
    assert coordinator._mydata["wb0-active-phases"] == 7


def test_wallbox_energy_rounding_preserves_precision():
    """Wallbox energy values keep three decimal places."""
    from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

    assert E3DCProxy._round_or_none(1.23456, 3) == 1.235
    assert E3DCProxy._round_or_none(123.4, 0) == 123.0
    assert E3DCProxy._round_or_none(True, 3) is None
    assert E3DCProxy._round_or_none(None, 3) is None


@pytest.mark.asyncio
async def test_wallbox_probe_retries_are_capped(coordinator, monkeypatch):
    """Transient wallbox probe failures are retried a bounded number of times."""
    _supported_system_probes(coordinator)
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator.proxy.get_wallbox_diagnostics.side_effect = HomeAssistantError(
        "transient"
    )
    coordinator.proxy.get_wallbox_phase_data.side_effect = E3DCFeatureUnsupportedError(
        "unsupported"
    )
    reload = MagicMock()
    coordinator.hass.config_entries.async_schedule_reload = reload

    await coordinator.async_detect_wallbox_capabilities()
    assert coordinator._pending_wallbox_probes
    for _ in range(coordinator_module._MAX_CAPABILITY_RETRIES + 2):
        coordinator._capability_retry_ready_at = 0
        await coordinator._async_retry_unknown_capabilities()

    assert not coordinator._pending_wallbox_probes
    assert coordinator.proxy.get_wallbox_diagnostics.call_count == (
        1 + coordinator_module._MAX_CAPABILITY_RETRIES
    )
    reload.assert_not_called()


@pytest.mark.asyncio
async def test_wallbox_optional_skips_disabled_entities(coordinator, hass):
    """Disabled optional wallbox entities do not trigger RSCP polling."""
    coordinator._wallboxes = [
        {"index": 0, "key": "wb0", "deviceInfo": MagicMock()},
    ]
    coordinator._wallbox_capabilities = {
        0: {"wallbox_diag": True, "wallbox_phases": True}
    }
    coordinator._mydata = {}
    coordinator.data = coordinator._mydata
    coordinator.proxy.get_wallbox_data.return_value = {}
    coordinator.proxy.get_wallbox_ems_settings.return_value = {
        "battery-before-car-mode": False,
        "battery-to-car-mode": False,
        "battery-wallbox-discharge-limit": 0,
        "wallbox-enforce-power-assignment": False,
    }
    _register_wallbox_entities(
        hass,
        coordinator,
        "wb0",
        (
            "diag-errors",
            "diag-warnings",
            "diag-temp-1",
            "diag-temp-2",
            "power-l1",
            "energy-l1",
            "active-phases",
        ),
        enabled=False,
    )

    await coordinator._load_and_process_wallbox_data(include_optional=True)

    coordinator.proxy.get_wallbox_diagnostics.assert_not_called()
    coordinator.proxy.get_wallbox_phase_data.assert_not_called()
