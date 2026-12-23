"""Tests for reading the device network address."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from e3dc import NotAvailableError, SendError
from e3dc._rscpTags import RscpTag
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp.const import CONF_RSCPKEY
from custom_components.e3dc_rscp.e3dc_proxy import (
    E3DCFeatureUnsupportedError,
    E3DCProxy,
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


def test_network_info_requests_only_the_ip_address():
    """Only the IP tag is read; no unused network fields are requested."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequestTag.return_value = "192.168.1.10"

    data = proxy.get_network_info(retries=0)

    assert data == {"ip_address": "192.168.1.10"}
    assert e3dc.sendRequestTag.call_count == 1
    assert e3dc.sendRequestTag.call_args.args[0] is RscpTag.INFO_REQ_IP_ADDRESS
    assert e3dc.sendRequestTag.call_args.kwargs == {
        "retries": 0,
        "keepAlive": True,
    }


def test_ip_not_available_maps_to_unsupported_feature():
    """A raw pye3dc NotAvailableError is mapped by the decorator."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequestTag.side_effect = NotAvailableError()

    with pytest.raises(E3DCFeatureUnsupportedError):
        proxy.get_network_info(retries=0)


def test_ip_send_error_maps_to_communication_error():
    """A raw pye3dc SendError is mapped instead of being swallowed."""
    proxy, e3dc = _make_proxy()
    e3dc.sendRequestTag.side_effect = SendError("Max retries reached")

    with pytest.raises(HomeAssistantError) as err:
        proxy.get_network_info(retries=0)
    assert not isinstance(err.value, E3DCFeatureUnsupportedError)
