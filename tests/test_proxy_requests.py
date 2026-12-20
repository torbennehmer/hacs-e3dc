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

    def test_get_dcdc_data_uses_index_and_retries(self):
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

        data = proxy.get_dcdc_data(1, retries=0)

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
        assert request[2][0] == (RscpTag.DCDC_INDEX, RscpType.Uint16, 1)
        assert e3dc.sendRequest.call_args.kwargs["retries"] == 0

    def test_get_dcdc_count(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequestTag.return_value = 2

        assert proxy.get_dcdc_count(retries=0) == 2
        assert e3dc.sendRequestTag.call_args.args[0] is (
            RscpTag.DCDC_REQ_COUNT_HW_CONTROLLER
        )

    def test_get_battery_cell_voltage_range_uses_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "BAT_REQ_DATA",
            "Container",
            [
                ("BAT_MAX_DCB_CELL_VOLTAGE", "Float32", 3.6),
                ("BAT_MIN_DCB_CELL_VOLTAGE", "Float32", 3.4),
            ],
        )

        data = proxy.get_battery_cell_voltage_range(2, retries=0)

        assert data == {"max_cell_voltage": 3.6, "min_cell_voltage": 3.4}
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][0] == (RscpTag.BAT_INDEX, RscpType.Uint16, 2)

    def test_get_battery_internals_uses_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "BAT_REQ_DATA",
            "Container",
            [
                ("BAT_BPM_STATUS", "UChar8", 1),
                (
                    "BAT_INTERNALS",
                    "Container",
                    [
                        ("BAT_INTERNAL_MAX_CHARGE_CURRENT", "Float32", 10.0),
                        ("BAT_INTERNAL_MAX_DISCHARGE_CURRENT", "Float32", 20.0),
                    ],
                ),
            ],
        )

        data = proxy.get_battery_internals(3, retries=0)

        assert data["bpm_status"] == 1
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][0] == (RscpTag.BAT_INDEX, RscpType.Uint16, 3)

    def test_get_pvi_on_grid_uses_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "PVI_REQ_DATA",
            "Container",
            [
                ("PVI_ON_GRID", "Bool", True),
                ("PVI_LAST_ERROR", "CString", "3  [00000000]"),
            ],
        )

        data = proxy.get_pvi_on_grid(2, retries=0)

        assert data == {"on_grid": True, "last_error": "3  [00000000]"}
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][0] == (RscpTag.PVI_INDEX, RscpType.Uint16, 2)

    def test_get_pvi_power_and_energy_use_index_and_kebab_keys(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "PVI_REQ_DATA",
            "Container",
            [("PVI_AC_APPARENTPOWER", "Container", [("PVI_VALUE", "Float32", 5.5)])],
        )
        power = proxy.get_pvi_apparent_reactive_power(1, retries=0)
        assert "apparent-l1" in power
        assert "reactive-l1" in power
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][0] == (RscpTag.PVI_INDEX, RscpType.Uint16, 1)

        e3dc.sendRequest.return_value = (
            "PVI_REQ_DATA",
            "Container",
            [("PVI_AC_ENERGY_ALL", "Container", [("PVI_VALUE", "Float32", 10.0)])],
        )
        energy = proxy.get_pvi_ac_energy_all(1, retries=0)
        assert "energy-l1" in energy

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

        data = proxy.get_wallbox_phase_data(1, retries=0)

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

    def test_get_wallbox_diagnostics_uses_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_DIAG_ERRORS", "UChar8", 1),
                ("WB_DIAG_WARNINGS", "UChar8", 2),
                ("WB_DIAG_TEMP_1", "Float32", 30.0),
                ("WB_DIAG_TEMP_2", "Float32", 31.0),
            ],
        )
        data = proxy.get_wallbox_diagnostics(1, retries=0)
        assert data["diag_errors"] == 1
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][0] == (RscpTag.WB_INDEX, RscpType.UChar8, 1)

    def test_get_server_online_status_queries_both_tags(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequestTag.side_effect = [True, False]

        data = proxy.get_server_online_status(retries=0)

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

        data = proxy.get_network_info(retries=0)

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

    def test_ems_limits_use_kebab_keys(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequestTag.side_effect = [1000, 900, 1100, 800]
        data = proxy.get_used_charge_discharge_limits(retries=0)
        assert data == {
            "used-charge-limit": 1000,
            "used-discharge-limit": 900,
            "bat-charge-limit": 1100,
            "bat-discharge-limit": 800,
        }
