"""Tests for pye3dc error classification in the proxy layer."""

from __future__ import annotations

import pytest
from e3dc import NotAvailableError, SendError
from e3dc._e3dc_rscp_local import CommunicationError
from homeassistant.exceptions import HomeAssistantError

from custom_components.e3dc_rscp.e3dc_proxy import (
    E3DCFeatureUnsupportedError,
    e3dc_call,
)


def _send_error_context(error_name: str) -> SendError:
    """Build a SendError with the pye3dc CommunicationError context chain."""
    try:
        try:
            raise CommunicationError(error_name)
        except CommunicationError:
            raise SendError("Max retries reached")
    except SendError as ex:
        return ex


@pytest.mark.parametrize(
    "error_name",
    [
        "RSCP_ERR_NOT_AVAILABLE",
        "RSCP_ERR_UNKNOWN_TAG",
        "RSCP_ERR_NOT_HANDLED",
    ],
)
def test_unsupported_rscp_errors_are_classified(error_name):
    """Unsupported-tag RSCP errors become a dedicated exception."""

    @e3dc_call
    def call():
        raise _send_error_context(error_name)

    with pytest.raises(E3DCFeatureUnsupportedError):
        call()


def test_not_available_is_classified():
    """pye3dc's NotAvailableError is a definitive unsupported answer."""

    @e3dc_call
    def call():
        raise NotAvailableError()

    with pytest.raises(E3DCFeatureUnsupportedError):
        call()


def test_already_in_use_remains_transient():
    """RSCP_ERR_ALREADY_IN_USE is not treated as an unsupported feature."""

    @e3dc_call
    def call():
        raise _send_error_context("RSCP_ERR_ALREADY_IN_USE")

    with pytest.raises(HomeAssistantError) as err:
        call()
    assert not isinstance(err.value, E3DCFeatureUnsupportedError)
