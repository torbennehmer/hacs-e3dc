"""Tests for diagnostics redaction."""

from __future__ import annotations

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
