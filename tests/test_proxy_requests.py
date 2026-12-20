"""Tests for RSCP request construction in E3DCProxy."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag, RscpType

from custom_components.e3dc_rscp.const import CONF_RSCPKEY
from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

PROXY_PATH = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "e3dc_proxy.py"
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


class TestRscpEnumAttributes:
    """Every enum referenced in the proxy must exist in pye3dc."""

    def test_all_rscp_type_and_tag_attributes_exist(self):
        tree = ast.parse(PROXY_PATH.read_text())
        missing: list[str] = []
        checked = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or not isinstance(
                node.value, ast.Name
            ):
                continue
            if node.value.id == "RscpType":
                checked += 1
                if not hasattr(RscpType, node.attr):
                    missing.append(f"RscpType.{node.attr}")
            elif node.value.id == "RscpTag":
                checked += 1
                if not hasattr(RscpTag, node.attr):
                    missing.append(f"RscpTag.{node.attr}")
        assert checked > 100
        assert missing == []


class TestMonitoringGetters:
    """Tests for monitoring getters and response parsing."""

    def test_get_dcdc_data_parses_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "DCDC_REQ_DATA",
            "Container",
            [
                (
                    "DCDC_STATUS_AS_STRING",
                    "Container",
                    [
                        ("DCDC_STATE_AS_STRING", "CString", "IDLE"),
                        ("DCDC_SUBSTATE_AS_STRING", "CString", "RA_OFF"),
                    ],
                ),
                ("DCDC_U_BAT", "Float32", 240.5),
                ("DCDC_U_DCL", "Float32", 380.0),
                ("DCDC_I_BAT", "Float32", 1.25),
                ("DCDC_I_DCL", "Float32", 0.8),
                ("DCDC_P_BAT", "Float32", 300.0),
                ("DCDC_P_DCL", "Float32", 304.0),
            ],
        )

        data = proxy.get_dcdc_data(0)

        assert data == {
            "state": "IDLE",
            "substate": "RA_OFF",
            "u_bat": 240.5,
            "u_dcl": 380.0,
            "i_bat": 1.25,
            "i_dcl": 0.8,
            "p_bat": 300.0,
            "p_dcl": 304.0,
        }
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.DCDC_REQ_DATA
        assert request[1] is RscpType.Container
        assert request[2][0] == (RscpTag.DCDC_INDEX, RscpType.Uint16, 0)

    def test_get_wallbox_phase_data_rounds_and_rejects_errors(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_PM_POWER_L1", "Double64", 1.4),
                ("WB_PM_POWER_L2", "Double64", 3378.6),
                ("WB_PM_POWER_L3", "Double64", "ERROR"),
                ("WB_PM_ENERGY_L1", "Double64", 0.74),
                ("WB_PM_ENERGY_L2", "Double64", None),
                ("WB_PM_ENERGY_L3", "Double64", 0.70),
                ("WB_PM_ACTIVE_PHASES", "UChar8", 7),
            ],
        )

        data = proxy.get_wallbox_phase_data(1)

        assert data["power_l1"] == 1
        assert data["power_l2"] == 3379
        assert data["power_l3"] is None
        assert data["energy_l1"] == 0.74
        assert data["energy_l2"] is None
        assert data["energy_l3"] == 0.7
        assert data["active_phases"] == 7
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.WB_REQ_DATA
        assert request[2][0] == (RscpTag.WB_INDEX, RscpType.UChar8, 1)

    @pytest.mark.parametrize(
        ("value", "digits", "expected"),
        [
            (1.4, 0, 1),
            (True, 0, None),
            ("1.4", 0, None),
            (None, 0, None),
            (0.74, 1, 0.7),
            (123.456, 2, 123.46),
        ],
    )
    def test_round_or_none(self, value, digits, expected):
        assert E3DCProxy._round_or_none(value, digits) == expected

    def test_get_server_online_status_queries_both_tags(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequestTag.side_effect = [True, False]

        data = proxy.get_server_online_status()

        assert data == {"server_online": True, "system_rebooting": False}
        tags = [call.args[0] for call in e3dc.sendRequestTag.call_args_list]
        assert tags == [RscpTag.SRV_REQ_IS_ONLINE, RscpTag.SYS_REQ_IS_SYSTEM_REBOOTING]

    def test_get_network_info_queries_all_tags(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequestTag.side_effect = [
            "192.168.1.10",
            "255.255.255.0",
            "192.168.1.1",
            "1.1.1.1",
            True,
        ]

        data = proxy.get_network_info()

        assert data == {
            "ip_address": "192.168.1.10",
            "subnet_mask": "255.255.255.0",
            "gateway": "192.168.1.1",
            "dns": "1.1.1.1",
            "dhcp_status": True,
        }
        tags = [call.args[0] for call in e3dc.sendRequestTag.call_args_list]
        assert tags == [
            RscpTag.INFO_REQ_IP_ADDRESS,
            RscpTag.INFO_REQ_SUBNET_MASK,
            RscpTag.INFO_REQ_GATEWAY,
            RscpTag.INFO_REQ_DNS,
            RscpTag.INFO_REQ_DHCP_STATUS,
        ]
