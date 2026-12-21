"""Tests for RSCP request construction in E3DCProxy."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag, RscpType
from homeassistant.exceptions import HomeAssistantError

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


class TestConfigurationWrites:
    """Writes use the RSCP data types defined by the protocol."""

    @pytest.mark.parametrize(
        ("method", "args", "tag", "rscp_type", "value"),
        [
            (
                "set_generator_mode",
                (2,),
                RscpTag.EMS_REQ_SET_GENERATOR_MODE,
                RscpType.Uint32,
                2,
            ),
            (
                "set_regulator_mode",
                (1,),
                RscpTag.EMS_REQ_SET_REGULATOR_MODE,
                RscpType.Uint32,
                1,
            ),
            (
                "set_regulator_strategy",
                (2,),
                RscpTag.EMS_REQ_SET_REGULATOR_STRATEGY,
                RscpType.Uint32,
                2,
            ),
            ("set_ep_delay", (30,), RscpTag.EMS_REQ_SET_EP_DELAY, RscpType.UChar8, 30),
            (
                "set_peak_shaving_power",
                (4000,),
                RscpTag.EMS_REQ_SET_PEAK_SHAVING_POWER,
                RscpType.Uint32,
                4000,
            ),
            (
                "set_ep_wallbox_allow",
                (True,),
                RscpTag.EMS_REQ_SET_EP_WALLBOX_ALLOW,
                RscpType.Bool,
                True,
            ),
            (
                "set_error_buzzer_enabled",
                (False,),
                RscpTag.EMS_REQ_SET_ERROR_BUZZER_ENABLED,
                RscpType.Bool,
                False,
            ),
        ],
    )
    def test_simple_setters(self, method, args, tag, rscp_type, value):
        proxy, e3dc = _make_proxy()
        getattr(proxy, method)(*args)
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (tag, rscp_type, value)

    def test_set_ep_reserve_uses_se_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "SE_EP_RESERVE",
            "Container",
            [("SE_PARAM_EP_RESERVE_W", "Float32", 500.0)],
        )
        proxy.set_ep_reserve(500)
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (
            RscpTag.SE_REQ_SET_EP_RESERVE,
            RscpType.Container,
            [
                (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 0),
                (RscpTag.SE_PARAM_EP_RESERVE_W, RscpType.Float32, 500.0),
            ],
        )

    def test_get_ep_reserve_parses_se_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "SE_EP_RESERVE",
            "Container",
            [
                ("SE_PARAM_EP_RESERVE_W", "Float32", 5907.0),
                ("SE_PARAM_EP_RESERVE_MAX_W", "Float32", 11814.0),
            ],
        )
        assert proxy.get_ep_reserve() == 5907.0
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (RscpTag.SE_REQ_EP_RESERVE, RscpType.NoneType, None)

    def test_set_ep_reserve_rejects_missing_response_value(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("SE_EP_RESERVE", "Container", [])

        with pytest.raises(HomeAssistantError, match="rejected command"):
            proxy.set_ep_reserve(500)

    @pytest.mark.parametrize("enabled", [True, False])
    def test_battery_training_mode_container(self, enabled):
        proxy, e3dc = _make_proxy()
        proxy.set_battery_training_mode(enabled)
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.BAT_REQ_DATA
        assert request[1] is RscpType.Container
        assert request[2] == [
            (RscpTag.BAT_INDEX, RscpType.Uint16, 0),
            (RscpTag.BAT_REQ_SET_TRAINING_MODE, RscpType.Bool, enabled),
        ]

    def test_pvi_derate_uses_uint32_container(self):
        proxy, e3dc = _make_proxy()
        proxy.set_pvi_derate_to_power(5000)
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.PVI_REQ_DATA
        assert request[1] is RscpType.Container
        assert request[2] == [
            (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
            (RscpTag.PVI_REQ_DERATE_TO_POWER, RscpType.Uint32, 5000),
        ]

    def test_abort_wallbox_charging_uses_set_tag_and_bool(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("WB_SET_ABORT_CHARGING", "Bool", True)
        assert proxy.abort_wallbox_charging(2) is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.WB_REQ_DATA
        assert request[2] == [
            (RscpTag.WB_INDEX, RscpType.UChar8, 2),
            (RscpTag.WB_REQ_SET_ABORT_CHARGING, RscpType.Bool, True),
        ]

    def test_start_emergency_power_test_uses_bool(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("EMS_START_EMERGENCYPOWER_TEST", "UChar8", 1)
        assert proxy.start_emergency_power_test() is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (
            RscpTag.EMS_REQ_START_EMERGENCYPOWER_TEST,
            RscpType.Bool,
            True,
        )

    def test_wallbox_auto_phase_getter_and_setter(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_AUTO_PHASE_SWITCH_ENABLED", "Bool", True)],
        )
        assert proxy.get_wallbox_auto_phase_switch(1) is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2] == [
            (RscpTag.WB_INDEX, RscpType.UChar8, 1),
            (RscpTag.WB_REQ_AUTO_PHASE_SWITCH_ENABLED, RscpType.NoneType, None),
        ]

        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_AUTO_PHASE_SWITCH_ENABLED", "Bool", False)],
        )
        proxy.set_wallbox_auto_phase_switch(False, 1)
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2] == [
            (RscpTag.WB_INDEX, RscpType.UChar8, 1),
            (
                RscpTag.WB_REQ_SET_AUTO_PHASE_SWITCH_ENABLED,
                RscpType.Bool,
                False,
            ),
        ]

    def test_pvi_device_silence_getter_uses_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "PVI_REQ_DATA",
            "Container",
            [("PVI_DEVICE_SILENCE", "Bool", True)],
        )
        assert proxy.get_pvi_device_silence() is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.PVI_REQ_DATA
        assert request[2] == [
            (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
            (RscpTag.PVI_REQ_DEVICE_SILENCE, RscpType.NoneType, None),
        ]


class TestWriteResponseValidation:
    """Successful transport is not enough; the device must acknowledge writes."""

    def test_scalar_response_mismatch_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "EMS_SET_REGULATOR_MODE",
            "UChar8",
            0,
        )
        with pytest.raises(HomeAssistantError, match="rejected command"):
            proxy.set_regulator_mode(1)

    def test_scalar_response_matching_value_succeeds(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "EMS_SET_REGULATOR_MODE",
            "UChar8",
            1,
        )
        proxy.set_regulator_mode(1)

    def test_scalar_response_unexpected_tag_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("EMS_REGULATOR_MODE", "UChar8", 1)
        with pytest.raises(HomeAssistantError, match="unexpected response tag"):
            proxy.set_regulator_mode(1)

    def test_ep_reserve_response_with_float_noise_succeeds(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "SE_EP_RESERVE",
            "Container",
            [("SE_PARAM_EP_RESERVE_W", "Float32", 50.002079)],
        )
        proxy.set_ep_reserve(50)

    def test_boolean_false_response_is_valid_echo(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "EMS_SET_ERROR_BUZZER_ENABLED",
            "Bool",
            False,
        )
        proxy.set_error_buzzer_enabled(False)

    def test_generic_true_acknowledgement_is_accepted(self):
        """The device acknowledges successful writes with a boolean True flag."""
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "EMS_SET_PEAK_SHAVING_POWER",
            "Bool",
            True,
        )
        proxy.set_peak_shaving_power(4000)

        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_AUTO_PHASE_SWITCH_ENABLED", "Bool", True)],
        )
        proxy.set_wallbox_auto_phase_switch(False, 1)

    def test_positive_success_flag_is_accepted(self):
        """Some writes acknowledge success with a 1 flag instead of the value."""
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("EMS_SET_EP_DELAY", "UChar8", 1)
        proxy.set_ep_delay(5)

    def test_container_response_mismatch_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_AUTO_PHASE_SWITCH_ENABLED", "Bool", False)],
        )
        with pytest.raises(HomeAssistantError, match="rejected command"):
            proxy.set_wallbox_auto_phase_switch(True, 1)

    def test_container_response_missing_ack_tag_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_INDEX", "UChar8", 0)],
        )
        with pytest.raises(HomeAssistantError, match="missing acknowledgement"):
            proxy.set_wallbox_auto_phase_switch(False, 1)

        e3dc.sendRequest.return_value = ("BAT_REQ_DATA", "Container", [])
        with pytest.raises(HomeAssistantError, match="missing acknowledgement"):
            proxy.set_battery_training_mode(True)


class TestActionAcknowledgement:
    """Action commands must validate their acknowledgement, including containers."""

    @pytest.mark.parametrize(
        ("method", "args", "response_tag"),
        [
            (
                "start_emergency_power_test",
                (),
                RscpTag.EMS_START_EMERGENCYPOWER_TEST,
            ),
            ("confirm_errors", (), RscpTag.EMS_CONFIRM_ERRORS),
            (
                "abort_wallbox_charging",
                (0,),
                RscpTag.WB_SET_ABORT_CHARGING,
            ),
            ("restart_application", (), RscpTag.SYS_RESTART_APPLICATION),
        ],
    )
    @pytest.mark.parametrize("payload", [None, True, 1])
    def test_none_and_positive_payload_succeed(
        self, method, args, response_tag, payload
    ):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (response_tag.name, "NoneType", payload)

        assert getattr(proxy, method)(*args) is True

    @pytest.mark.parametrize(
        ("method", "args", "response_tag"),
        [
            (
                "start_emergency_power_test",
                (),
                RscpTag.EMS_START_EMERGENCYPOWER_TEST,
            ),
            ("confirm_errors", (), RscpTag.EMS_CONFIRM_ERRORS),
            (
                "abort_wallbox_charging",
                (0,),
                RscpTag.WB_SET_ABORT_CHARGING,
            ),
            ("restart_application", (), RscpTag.SYS_RESTART_APPLICATION),
        ],
    )
    @pytest.mark.parametrize("payload", [False, 0])
    def test_explicit_false_payload_is_rejected(
        self, method, args, response_tag, payload
    ):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (response_tag.name, "Bool", payload)

        with pytest.raises(HomeAssistantError, match="rejected command"):
            getattr(proxy, method)(*args)

    def test_unexpected_scalar_response_tag_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("ACK", "Bool", True)

        with pytest.raises(HomeAssistantError, match="unexpected response tag"):
            proxy.confirm_errors()

    def test_nested_container_acknowledgement(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_INDEX", "UChar8", 0),
                ("WB_SET_ABORT_CHARGING", "Bool", True),
            ],
        )
        assert proxy.abort_wallbox_charging(0) is True

        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [
                ("WB_INDEX", "UChar8", 0),
                ("WB_SET_ABORT_CHARGING", "Bool", False),
            ],
        )
        with pytest.raises(HomeAssistantError, match="rejected command"):
            proxy.abort_wallbox_charging(0)

    def test_container_without_ack_tag_is_rejected(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "WB_REQ_DATA",
            "Container",
            [("WB_INDEX", "UChar8", 0)],
        )
        with pytest.raises(HomeAssistantError, match="missing acknowledgement"):
            proxy.abort_wallbox_charging(0)
