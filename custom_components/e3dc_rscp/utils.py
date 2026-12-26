"""Utility functions for E3DC RSCP integration."""

import logging
import math
from collections.abc import Mapping
from typing import Any

from .const import CONF_RSCPKEY, DOMAIN

from .e3dc_proxy import E3DCProxy
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_PORT,
)
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

_LOGGER = logging.getLogger(__name__)


def as_int_or_none(value: Any | None) -> int | None:
    """Convert value to int if possible, otherwise return None."""
    if value is None:
        return None

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_float_or_none(value: Any | None) -> float | None:
    """Convert value to float if possible, otherwise return None."""
    if value is None:
        return None

    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def finite_float_or_none(value: Any | None) -> float | None:
    """Return value as float, or None if missing or not finite (NaN/inf).

    The E3DC can report NaN for DB statistics, e.g. right after production starts.
    Home Assistant rejects non-finite states on numeric sensors.
    """
    number = as_float_or_none(value)
    if number is None or not math.isfinite(number):
        return None
    return number


def async_register_device(
    hass: HomeAssistant,
    config_entry_id: str,
    device_info: dr.DeviceInfo | Mapping[str, Any],
) -> str:
    """Explicitly register a device and return its device registry id.

    Used to resolve the registry id of "via" devices (the E3DC hub for
    wallboxes and battery packs, a battery pack for its modules) before the
    entity platform would otherwise create them implicitly.
    """
    # Since HA 2026.12 DeviceInfo is a dataclass and unpacking it is deprecated.
    fields = (
        dict(device_info) if isinstance(device_info, Mapping) else device_info.as_dict()
    )
    device_registry = dr.async_get(hass)
    entry = device_registry.async_get_or_create(
        config_entry_id=config_entry_id, **fields
    )
    return entry.id


async def initialize_farm_controller_flow_if_needed(
    hass, proxy: E3DCProxy, username: str | None, password: str | None, rscp: str | None
) -> None:
    """Check if farm controller flow needs to be initiated and do so if needed."""
    remote_control_ip: str | None = proxy.get_remote_control_ip()
    _LOGGER.debug(f"Found remote control IP: {remote_control_ip}")

    if remote_control_ip:
        # Initiate sub-flow for farm controller configuration.

        parts = remote_control_ip.rsplit(":", 1)
        if len(parts) == 2:
            host = parts[0]
            port = int(parts[1])
            controller_found = False

            # Try to find existing controller entry
            for entry in hass.config_entries.async_entries(DOMAIN):
                is_host_and_port_match = (
                    entry.data.get(CONF_HOST) == host
                    and entry.data.get(CONF_PORT) == port
                )
                is_title_match = entry.title == f"E3DC Farm Controller at {host}"
                _LOGGER.debug(
                    f"Checking existing entry {entry.title} for host/port match: {is_host_and_port_match}, title match: {is_title_match}"
                )
                if is_host_and_port_match or is_title_match:
                    controller_found = True

            if not controller_found:
                _LOGGER.debug(f"Creating sub-flow for farm controller at {host}:{port}")
                await hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={
                        "source": SOURCE_INTEGRATION_DISCOVERY,
                        "title_placeholders": {
                            "name": f"E3DC Farm Controller at {host}"
                        },
                    },
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                        CONF_RSCPKEY: rscp,
                    },
                )
