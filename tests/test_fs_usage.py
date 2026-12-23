"""Tests for filesystem usage parsing."""

from __future__ import annotations

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.e3dc_rscp.coordinator import _parse_fs_usage_percent


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("36%", 36),
        (" 36 % ", 36),
        ("0%", 0),
        ("100%", 100),
        ("42.5%", 42.5),
        (42, 42),
        (42.5, 42.5),
        ("n/a", None),
        ("", None),
        ("   ", None),
        ("%", None),
        (None, None),
        (True, None),
        (False, None),
        (float("nan"), None),
        (float("inf"), None),
    ],
)
def test_parse_fs_usage_percent(value, expected):
    """Text percentages and numbers are parsed; invalid values become None."""
    result = _parse_fs_usage_percent(value)
    assert result == expected
    if expected is None:
        assert result is None


@pytest.mark.asyncio
async def test_system_info_loader_parses_filesystem_usage(coordinator, hass):
    """The real text value 36% is stored as numeric 36 while size stays text."""
    coordinator._capabilities["sys_fs_usage"] = True
    ent_reg = er.async_get(hass)
    for key in ("sys-fs-use-percent", "sys-fs-size"):
        ent_reg.async_get_or_create(
            domain="sensor",
            platform="e3dc_rscp",
            unique_id=f"{coordinator.uid}_{key}",
            config_entry=coordinator.config_entry,
        )
    coordinator.proxy.get_fs_usage.return_value = {
        "fs_size": "1.5G",
        "fs_use_percent": "36%",
    }

    await coordinator._load_and_process_system_info_extended(
        include_server=False, include_slow=True
    )

    assert coordinator._mydata["sys-fs-use-percent"] == 36
    assert coordinator._mydata["sys-fs-size"] == "1.5G"
