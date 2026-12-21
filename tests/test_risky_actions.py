"""Tests for risky system actions."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from e3dc._rscpTags import RscpTag, RscpType
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import button as button_platform
from custom_components.e3dc_rscp.const import CONF_RSCPKEY
from custom_components.e3dc_rscp.e3dc_proxy import E3DCProxy

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "e3dc_rscp" / "translations"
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


class TestRiskyProxyRequests:
    """Container and value layout of risky RSCP writes."""

    def test_system_reboot(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("SYS_SYSTEM_REBOOT", "Int32", 1)
        assert proxy.system_reboot() is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request == (RscpTag.SYS_REQ_SYSTEM_REBOOT, RscpType.NoneType, None)

    def test_system_reboot_refused_status_zero(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("SYS_SYSTEM_REBOOT", "Int32", 0)
        with pytest.raises(HomeAssistantError, match="refused system reboot"):
            proxy.system_reboot()

    def test_pvi_self_test_uses_container(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("PVI_SELF_TEST", "UChar8", 1)
        assert proxy.pvi_self_test() is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.PVI_REQ_DATA
        assert request[1] is RscpType.Container
        assert request[2] == [
            (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
            (RscpTag.PVI_REQ_SELF_TEST, RscpType.UChar8, 1),
        ]

    def test_discharge_until_empty_uses_int32(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("BAT_SET_DISCHARGE_UNTIL_EMPTY", "Int32", 1)
        assert proxy.discharge_until_empty() is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.BAT_REQ_DATA
        assert request[2] == [
            (RscpTag.BAT_INDEX, RscpType.Uint16, 0),
            (RscpTag.BAT_REQ_SET_DISCHARGE_UNTIL_EMPTY, RscpType.Int32, 1),
        ]

    def test_dcdc_idle_uses_container_and_index(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("DCDC_SET_IDLE", "None", None)
        assert proxy.set_dcdc_idle(3) is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.DCDC_REQ_DATA
        assert request[1] is RscpType.Container
        assert request[2] == [
            (RscpTag.DCDC_INDEX, RscpType.Uint16, 3),
            (RscpTag.DCDC_REQ_SET_IDLE, RscpType.NoneType, None),
        ]

    def test_dcdc_power_uses_container_index_and_double(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("DCDC_SET_POWER", "Double64", 1500.0)
        assert proxy.set_dcdc_power(1500, 2) is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.DCDC_REQ_DATA
        assert request[2] == [
            (RscpTag.DCDC_INDEX, RscpType.Uint16, 2),
            (RscpTag.DCDC_REQ_SET_POWER, RscpType.Double64, 1500.0),
        ]
        assert isinstance(request[2][1][2], float)

    def test_dcdc_power_rejects_mismatch(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("DCDC_SET_POWER", "Double64", 1000.0)
        with pytest.raises(HomeAssistantError, match="rejected command"):
            proxy.set_dcdc_power(1500, 2)

    def test_wallbox_charge_full_uses_bool(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("WB_SET_CHARGE_FULL", "Bool", True)
        assert proxy.set_wallbox_charge_full(1) is True
        request = e3dc.sendRequest.call_args.args[0]
        assert request[0] is RscpTag.WB_REQ_DATA
        assert request[2] == [
            (RscpTag.WB_INDEX, RscpType.UChar8, 1),
            (RscpTag.WB_REQ_SET_CHARGE_FULL, RscpType.Bool, True),
        ]

    @pytest.mark.parametrize(
        ("method", "args", "response_tag"),
        [
            ("pvi_self_test", (), RscpTag.PVI_SELF_TEST),
            ("discharge_until_empty", (), RscpTag.BAT_SET_DISCHARGE_UNTIL_EMPTY),
            ("set_wallbox_charge_full", (1,), RscpTag.WB_SET_CHARGE_FULL),
        ],
    )
    def test_actions_accept_none_acknowledgement(self, method, args, response_tag):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (response_tag.name, "NoneType", None)

        assert getattr(proxy, method)(*args) is True

    @pytest.mark.parametrize(
        ("method", "args", "response_tag", "payload"),
        [
            ("pvi_self_test", (), RscpTag.PVI_SELF_TEST, False),
            ("pvi_self_test", (), RscpTag.PVI_SELF_TEST, 0),
            ("discharge_until_empty", (), RscpTag.BAT_SET_DISCHARGE_UNTIL_EMPTY, 0),
            ("set_wallbox_charge_full", (1,), RscpTag.WB_SET_CHARGE_FULL, False),
        ],
    )
    def test_actions_reject_explicit_rejection(
        self, method, args, response_tag, payload
    ):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (response_tag.name, "Bool", payload)

        with pytest.raises(HomeAssistantError, match="rejected command"):
            getattr(proxy, method)(*args)

    @pytest.mark.parametrize(
        ("method", "args", "response_tag"),
        [
            ("pvi_self_test", (), RscpTag.PVI_SELF_TEST),
            ("discharge_until_empty", (), RscpTag.BAT_SET_DISCHARGE_UNTIL_EMPTY),
            ("set_dcdc_idle", (0,), RscpTag.DCDC_SET_IDLE),
            ("set_wallbox_charge_full", (1,), RscpTag.WB_SET_CHARGE_FULL),
        ],
    )
    def test_nested_container_rejection_is_surfaced(self, method, args, response_tag):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = (
            "DEVICE_DATA",
            "Container",
            [
                ("INDEX", "Uint16", 0),
                (response_tag.name, "Bool", False),
            ],
        )

        with pytest.raises(HomeAssistantError, match="rejected command"):
            getattr(proxy, method)(*args)

    def test_wallbox_charge_full_can_be_disabled(self):
        proxy, e3dc = _make_proxy()
        e3dc.sendRequest.return_value = ("WB_SET_CHARGE_FULL", "Bool", True)
        proxy.set_wallbox_charge_full(1, False)
        request = e3dc.sendRequest.call_args.args[0]
        assert request[2][1] == (RscpTag.WB_REQ_SET_CHARGE_FULL, RscpType.Bool, False)


class TestRiskyCoordinatorActions:
    """Risky actions propagate errors and pass parameters through."""

    @pytest.mark.asyncio
    async def test_actions_success(self, coordinator):
        coordinator.proxy.system_reboot.return_value = True
        coordinator.proxy.pvi_self_test.return_value = True
        coordinator.proxy.discharge_until_empty.return_value = True
        coordinator.proxy.set_dcdc_idle.return_value = True
        coordinator.proxy.set_dcdc_power.return_value = None
        coordinator.proxy.set_wallbox_charge_full.return_value = True

        await coordinator.async_system_reboot()
        await coordinator.async_pvi_self_test()
        await coordinator.async_discharge_until_empty()
        await coordinator.async_set_dcdc_idle(1)
        await coordinator.async_set_dcdc_power(1200, 2)
        await coordinator.async_wallbox_charge_full(1)

        coordinator.proxy.system_reboot.assert_called_once()
        coordinator.proxy.pvi_self_test.assert_called_once()
        coordinator.proxy.discharge_until_empty.assert_called_once()
        coordinator.proxy.set_dcdc_idle.assert_called_once_with(1)
        coordinator.proxy.set_dcdc_power.assert_called_once_with(1200, 2)
        coordinator.proxy.set_wallbox_charge_full.assert_called_once_with(1, True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "args", "proxy_method", "message"),
        [
            ("async_system_reboot", (), "system_reboot", "reboot system"),
            ("async_pvi_self_test", (), "pvi_self_test", "PVI self-test"),
            (
                "async_discharge_until_empty",
                (),
                "discharge_until_empty",
                "discharge battery",
            ),
            ("async_set_dcdc_idle", (), "set_dcdc_idle", "DCDC to idle"),
            (
                "async_wallbox_charge_full",
                (0,),
                "set_wallbox_charge_full",
                "charge-full",
            ),
        ],
    )
    async def test_actions_raise_on_error(
        self, coordinator, method, args, proxy_method, message
    ):
        getattr(coordinator.proxy, proxy_method).side_effect = HomeAssistantError(
            "Communication Failure: Failed to send data"
        )
        with pytest.raises(HomeAssistantError, match=message):
            await getattr(coordinator, method)(*args)

    @pytest.mark.asyncio
    async def test_action_raises_on_false_result(self, coordinator):
        coordinator.proxy.system_reboot.side_effect = HomeAssistantError(
            "Device refused system reboot"
        )
        with pytest.raises(HomeAssistantError, match="refused system reboot"):
            await coordinator.async_system_reboot()


class TestRiskyButtonDefinitions:
    """Risky buttons are disabled by default and capability-gated."""

    def test_definitions_and_defaults(self):
        descriptions = {
            description.key: description for description in button_platform.BUTTONS
        }
        for key in (
            "system-reboot",
            "pvi-self-test",
            "discharge-until-empty",
            "dcdc-idle",
        ):
            assert key in descriptions
            assert descriptions[key].entity_registry_enabled_default is False
            assert descriptions[key].async_press_action is not None
        for key, capability in (
            ("pvi-self-test", "pvi_extended"),
            ("discharge-until-empty", "battery_cells"),
            ("dcdc-idle", "dcdc"),
        ):
            assert button_platform._BUTTON_CAPABILITY_KEYS[key] == capability

    @pytest.mark.parametrize("language", ["en", "de", "strings"])
    def test_risky_button_translations(self, language):
        if language == "strings":
            path = TRANSLATIONS_DIR.parent / "strings.json"
        else:
            path = TRANSLATIONS_DIR / f"{language}.json"
        data = json.loads(path.read_text())
        for key in (
            "system-reboot",
            "pvi-self-test",
            "discharge-until-empty",
            "dcdc-idle",
            "wallbox-charge-full",
        ):
            assert key in data["entity"]["button"]
