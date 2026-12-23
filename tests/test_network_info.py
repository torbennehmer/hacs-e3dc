"""Tests for tolerant network info reading."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp.const import CONF_RSCPKEY
from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy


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


def test_optional_network_tag_failure_keeps_ip_address():
    """A rejected optional tag (DNS) does not hide the IP address."""
    proxy, e3dc = _make_proxy()

    def send_tag(tag, **kwargs):
        if tag is RscpTag.INFO_REQ_DNS:
            raise HomeAssistantError("Communication Failure: Failed to send data")
        return {
            RscpTag.INFO_REQ_IP_ADDRESS: "192.168.1.10",
            RscpTag.INFO_REQ_SUBNET_MASK: "255.255.255.0",
            RscpTag.INFO_REQ_GATEWAY: "192.168.1.1",
            RscpTag.INFO_REQ_DHCP_STATUS: True,
        }[tag]

    e3dc.sendRequestTag.side_effect = send_tag

    data = proxy.get_network_info(retries=0)

    assert data == {
        "ip_address": "192.168.1.10",
        "subnet_mask": "255.255.255.0",
        "gateway": "192.168.1.1",
        "dns": None,
        "dhcp_status": True,
    }


def test_ip_address_failure_is_not_swallowed():
    """The required IP tag failure still propagates to the capability probe."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequestTag.side_effect = HomeAssistantError(
        "Communication Failure: E3DC not available"
    )

    with pytest.raises(HomeAssistantError):
        proxy.get_network_info(retries=0)
