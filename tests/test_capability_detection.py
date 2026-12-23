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

    assert coordinator.capabilities == {
        "sys_fs_usage": True,
        "sys_network": True,
        "sys_server": True,
        "sys_update": True,
        "emergency_power_reserve": True,
    }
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


def _register_system_entity(hass, coordinator, key, *, enabled: bool):
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    domain = (
        "binary_sensor"
        if key in ("sys-server-online", "sys-system-rebooting")
        else "sensor"
    )
    return ent_reg.async_get_or_create(
        domain=domain,
        platform="e3dc_rscp",
        unique_id=f"{coordinator.uid}_{key}",
        config_entry=coordinator.config_entry,
        disabled_by=None if enabled else er.RegistryEntryDisabler.INTEGRATION,
    )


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
