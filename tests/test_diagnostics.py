"""Tests for diagnostics redaction."""

from __future__ import annotations

from unittest.mock import MagicMock

from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp import diagnostics


def test_redacts_network_information_from_diagnostics():
    """IP address, gateway, DNS and related network values are not exposed."""
    dumper = object.__new__(diagnostics._DiagnosticsDumper)
    data = {
        "current_data": {
            "sys-ip-address": "192.168.60.220",
            "sys-subnet-mask": "255.255.255.0",
            "sys-gateway": "192.168.60.1",
            "sys-dns": "192.168.60.1",
            "sys-dhcp-status": "enabled",
            "ems-remaining-charge-power": 97,
        },
        "nested": {"ip_address": "10.0.0.2", "gateway": "10.0.0.1", "dns": "1.1.1.1"},
        "system-mac": "F8:AB:CD:EF:12:34",
    }

    dumper._redact_private_information(data)

    for key in (
        "sys-ip-address",
        "sys-subnet-mask",
        "sys-gateway",
        "sys-dns",
        "sys-dhcp-status",
    ):
        assert data["current_data"][key] == "<redacted>"
    assert data["current_data"]["ems-remaining-charge-power"] == 97
    assert data["nested"] == {
        "ip_address": "<redacted>",
        "gateway": "<redacted>",
        "dns": "<redacted>",
    }
    assert data["system-mac"].endswith("<redacted>")


def test_create_dump_does_not_mutate_source_data():
    """Redaction works on a deep copy and leaves live coordinator data intact."""
    dumper = object.__new__(diagnostics._DiagnosticsDumper)
    source = {
        "current_data": {
            "sys-ip-address": "192.168.60.220",
            "sys-dns": "192.168.60.1",
        },
        "system-mac": "F8:AB:CD:EF:12:34",
    }

    def fake_collect():
        dumper.result = source

    dumper._collect_data = fake_collect
    dumper.create_dump()

    assert source["current_data"]["sys-ip-address"] == "192.168.60.220"
    assert source["current_data"]["sys-dns"] == "192.168.60.1"
    assert source["system-mac"] == "F8:AB:CD:EF:12:34"
    dump = dumper.get_dump()
    assert dump["current_data"]["sys-ip-address"] == "<redacted>"
    assert dump["current_data"]["sys-dns"] == "<redacted>"
    assert dump["system-mac"].endswith("<redacted>")


def test_dump_contains_dcdc_and_cell_voltage_queries_per_index():
    """DC/DC and cell voltage data is dumped per index, failures are captured."""
    dumper = object.__new__(diagnostics._DiagnosticsDumper)
    dumper.e3dc = MagicMock()
    dumper.proxy = MagicMock()
    dumper.coordinator = MagicMock()
    dumper.coordinator.data = {"db-day-startts": 0}
    dumper.coordinator.dcdc_indices = [0, 1]
    dumper.coordinator.battery_indices = [0, 2]
    dumper.proxy.get_dcdc_count.return_value = 2

    def dcdc_data(index, retries):
        if index == 1:
            raise HomeAssistantError("dcdc failed")
        return {"u_bat": 56.0}

    dumper.proxy.get_dcdc_data.side_effect = dcdc_data
    dumper.proxy.get_battery_cell_voltage_range.side_effect = lambda index, retries: {
        "max_cell_voltage": 3.4 + index
    }

    dumper._collect_data()

    assert dumper.result["get_dcdc_count"] == 2
    assert dumper.result["get_dcdc_data"][0] == {"u_bat": 56.0}
    assert "dcdc failed" in "".join(dumper.result["get_dcdc_data"][1]["exception"])
    assert dumper.result["get_battery_cell_voltage_range"] == {
        0: {"max_cell_voltage": 3.4},
        2: {"max_cell_voltage": 5.4},
    }


def test_dump_skips_cell_voltages_without_battery_devices():
    """No cell voltage request is sent while battery devices are disabled."""
    dumper = object.__new__(diagnostics._DiagnosticsDumper)
    dumper.e3dc = MagicMock()
    dumper.proxy = MagicMock()
    dumper.coordinator = MagicMock()
    dumper.coordinator.data = {"db-day-startts": 0}
    dumper.coordinator.dcdc_indices = [0]
    dumper.coordinator.battery_indices = []

    dumper._collect_data()

    assert dumper.result["get_battery_cell_voltage_range"] == {}
    dumper.proxy.get_battery_cell_voltage_range.assert_not_called()
