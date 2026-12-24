"""Tests for PVI error decoding."""

from __future__ import annotations

import pytest

from custom_components.e3dc_rscp.coordinator import E3DCCoordinator


class TestDecodePviError:
    """Tests for E3DCCoordinator._decode_pvi_error."""

    @pytest.mark.parametrize(
        ("raw", "expected_state", "expected_status", "expected_active"),
        [
            ("3  [00000000]", "ok", "0x00000000", False),
            ("0 [00000000]", "ok", "0x00000000", False),
            (" 12  [0x00000000] ", "ok", "0x00000000", False),
            ("3  [00000001]", "3  [00000001]", "0x00000001", True),
            ("255 [DEADBEEF]", "255 [DEADBEEF]", "0xdeadbeef", True),
            ("7  [0000000a]", "7  [0000000a]", "0x0000000a", True),
        ],
    )
    def test_valid_error_strings(
        self, raw, expected_state, expected_status, expected_active
    ):
        """Error counter and hex bit field are parsed into state and attributes."""
        state, attrs = E3DCCoordinator._decode_pvi_error(raw)

        assert state == expected_state
        assert attrs == {
            "raw": raw,
            "error_counter": int(raw.strip().split()[0]),
            "error_status": expected_status,
            "error_active": expected_active,
        }

    def test_unparsable_string(self):
        """Strings without the expected format are kept raw."""
        state, attrs = E3DCCoordinator._decode_pvi_error("some error")

        assert state == "some error"
        assert attrs == {"raw": "some error"}

    @pytest.mark.parametrize("raw", [None, 0, 3.5, ["x"]])
    def test_non_string(self, raw):
        """Non-string values are passed through unchanged."""
        state, attrs = E3DCCoordinator._decode_pvi_error(raw)

        assert state is raw
        assert attrs is None
