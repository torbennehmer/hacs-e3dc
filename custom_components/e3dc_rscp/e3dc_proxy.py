"""Diagnostics support for E3DC RSCP."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
import logging
from typing import Any
from threading import Lock

import e3dc._rscpLib as e3dc_rscp_lib
from e3dc import E3DC, SendError, NotAvailableError, RSCPKeyError, AuthenticationError
from e3dc._rscpLib import rscpFindTag, rscpFindTagIndex
from e3dc._rscpTags import RscpTag, RscpType, PowermeterType, RscpError
from e3dc._e3dc_rscp_local import DEFAULT_PORT as RSCP_PORT, CommunicationError

from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from .const import CONF_RSCPKEY

_LOGGER = logging.getLogger(__name__)

FARM_PARAM_SERIALNO = "FARM_PARAM_SERIALNO"

# RSCP errors that prove the device does not implement a tag. Any other error
# (timeouts, connection failures, ALREADY_IN_USE, ...) is transient/ambiguous.
_UNSUPPORTED_RSCP_ERRORS = frozenset(
    {
        RscpError.RSCP_ERR_NOT_AVAILABLE.name,
        RscpError.RSCP_ERR_UNKNOWN_TAG.name,
        RscpError.RSCP_ERR_NOT_HANDLED.name,
    }
)


class E3DCFeatureUnsupportedError(HomeAssistantError):
    """Raised when the E3DC explicitly reports a tag as unsupported."""


def _is_unsupported_exception(ex: Exception) -> bool:
    """Return True when the exception chain carries an unsupported-tag error."""
    seen: set[int] = set()
    current: BaseException | None = ex
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, NotAvailableError):
            return True
        if isinstance(current, CommunicationError) and current.args:
            if str(current.args[0]) in _UNSUPPORTED_RSCP_ERRORS:
                return True
        current = current.__cause__ or current.__context__
    return False


class E3DCAlreadyInUseError(HomeAssistantError):
    """The E3DC rejected a request with RSCP_ERR_ALREADY_IN_USE."""


def _safe_tag_value(msg: Any, tag: RscpTag) -> Any:
    """Return the value of a nested RSCP tag, or None if missing."""
    found = rscpFindTag(msg, tag)
    if found is None:
        return None
    return found[2]


def _iter_tagged_children(msg: Any, tag: RscpTag):
    """Yield direct child messages matching ``tag`` from a container."""
    if msg is None or not isinstance(msg[2], list):
        return
    tag_name = tag.name
    for child in msg[2]:
        if child[0] == tag_name:
            yield child


def _normalize_rscp_value(value: Any) -> Any:
    """Make RSCP values JSON-/HA-attribute friendly."""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            return str(value)
    return value


class ThreadSafeE3DC(E3DC):
    """Thread-safe version of E3DC."""

    def __init__(self, *args, **kwargs) -> None:
        """Initialize the thread-safe E3DC."""
        self._lock = Lock()
        super().__init__(*args, **kwargs)

    def sendRequest(self, *args, **kwargs) -> Any:
        """Thread-safe sendRequest."""
        with self._lock:
            return super().sendRequest(*args, **kwargs)


def _is_already_in_use(ex: SendError) -> bool:
    """Check whether a SendError was caused by RSCP_ERR_ALREADY_IN_USE.

    pye3dc raises SendError from within its retry handler, so the underlying
    CommunicationError, carrying the RSCP error name, is the implicit context.
    """
    cause = ex.__cause__ or ex.__context__
    return (
        isinstance(cause, CommunicationError)
        and len(cause.args) > 0
        and cause.args[0] == RscpError.RSCP_ERR_ALREADY_IN_USE.name
    )


def e3dc_call(func) -> Callable[..., Any]:
    """Wrap e3dc call in boilerplate exception handling."""

    @wraps(func)
    def wrapper_handle_e3dc_ex(*args, **kwargs) -> Any:
        """Send a call to E3DC asynchronusly and do general exception handling."""
        try:
            return func(*args, **kwargs)
        except NotAvailableError as ex:
            _LOGGER.debug("E3DC tag is not available: %s", ex, exc_info=True)
            raise E3DCFeatureUnsupportedError("Feature not supported by E3DC") from ex
        except SendError as ex:
            if _is_unsupported_exception(ex):
                _LOGGER.debug("E3DC tag is not supported: %s", ex, exc_info=True)
                raise E3DCFeatureUnsupportedError(
                    "Feature not supported by E3DC"
                ) from ex
            _LOGGER.debug("Communication error with E3DC: %s", ex, exc_info=True)
            if _is_already_in_use(ex):
                raise E3DCAlreadyInUseError(
                    "Communication Failure: E3DC rejected request as already in use"
                ) from ex
            raise HomeAssistantError(
                "Communication Failure: Failed to send data"
            ) from ex
        except AuthenticationError as ex:
            _LOGGER.debug("Failed to authenticate with E3DC: %s", ex, exc_info=True)
            raise ConfigEntryAuthFailed("Failed to authenticate with E3DC") from ex
        except RSCPKeyError as ex:
            _LOGGER.debug(
                "Encryption error with E3DC, key invalid: %s", ex, exc_info=True
            )
            raise ConfigEntryAuthFailed(
                "Encryption Error with E3DC, key invalid"
            ) from ex
        except (HomeAssistantError, ConfigEntryAuthFailed):
            raise
        except Exception as ex:
            _LOGGER.debug("Fatal error when talking to E3DC: %s", ex, exc_info=True)
            raise HomeAssistantError("Fatal error when talking to E3DC") from ex

    return wrapper_handle_e3dc_ex


def _sanitize_rscp_value(value: Any) -> Any:
    """Return None for RSCP error strings returned inside response containers."""
    if isinstance(value, str) and value.strip().startswith("RSCP_ERR_"):
        return None
    return value


def _install_unknown_tag_tolerant_decoder() -> None:
    """Let pye3dc decode RSCP responses containing tags unknown to its enum.

    Newer wallboxes (for example Efy/Type 8) append extra session tags to
    WB_SESSION responses. pye3dc rejects the whole frame when one tag is
    missing from its enum, so unknown tags are kept under placeholder names
    and the known fields remain readable.
    """
    original = e3dc_rscp_lib.getStrRscpTag
    if getattr(original, "_e3dc_tolerant_unknown_tags", False):
        return

    def _get_str_rscp_tag(tag: Any) -> str:
        try:
            return original(tag)
        except (KeyError, ValueError):
            if isinstance(tag, int):
                return f"UNKNOWN_TAG_0x{tag:08X}"
            return str(tag)

    _get_str_rscp_tag._e3dc_tolerant_unknown_tags = True
    e3dc_rscp_lib.getStrRscpTag = _get_str_rscp_tag


_install_unknown_tag_tolerant_decoder()


def _tag_name(tag: Any) -> str:
    """Return the comparable name of an RSCP tag enum or string."""
    return getattr(tag, "name", str(tag))


def _is_positive_ack(value: Any) -> bool:
    """Return True for boolean/int success flags returned by write commands."""
    if isinstance(value, bool):
        return value
    return isinstance(value, int) and value == 1


def _write_values_equal(actual: Any, expected: Any) -> bool:
    """Compare an RSCP write response value with the requested value."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        if actual in (0, 1, False, True) and expected in (0, 1, False, True):
            return bool(actual) == bool(expected)
        return False
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        actual_value = float(actual)
        expected_value = float(expected)
        tolerance = max(0.01, abs(expected_value) * 1e-5)
        return abs(actual_value - expected_value) <= tolerance
    return actual == expected


def _find_nested_value(payload: Any, tag: RscpTag) -> tuple[bool, Any]:
    """Find a tag in a (possibly nested) RSCP container response."""
    if isinstance(payload, (list, tuple)):
        for item in payload:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            if _tag_name(item[0]) == _tag_name(tag):
                return True, item[2]
            found, value = _find_nested_value(item[2], tag)
            if found:
                return True, value
    return False, None


def _is_container_value(value: Any) -> bool:
    """Return True for decoded RSCP container payloads."""
    return isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes))


def _validate_write_response(
    result: Any,
    response_tags: tuple[RscpTag, ...],
    expected_value: Any,
    description: str,
    *,
    allow_none: bool = False,
) -> None:
    """Raise when a device response does not acknowledge the requested write."""
    if not isinstance(result, tuple) or len(result) < 3:
        return

    tag, payload = result[0], result[2]
    found = False
    value: Any = None

    if any(_tag_name(tag) == _tag_name(expected) for expected in response_tags):
        if _is_container_value(payload):
            for expected in response_tags:
                nested_found, nested_value = _find_nested_value(payload, expected)
                if nested_found:
                    found, value = True, nested_value
                    break
            if not found:
                found, value = True, payload
        else:
            found, value = True, payload
    elif _is_container_value(payload):
        for expected in response_tags:
            nested_found, nested_value = _find_nested_value(payload, expected)
            if nested_found:
                found, value = True, nested_value
                break
        if not found:
            raise HomeAssistantError(
                f"Device rejected command to {description} "
                f"(missing acknowledgement tag in {payload!r})"
            )

    if not found:
        raise HomeAssistantError(
            f"Device rejected command to {description} "
            f"(unexpected response tag {_tag_name(tag)})"
        )

    if value is None and allow_none:
        return
    if _is_positive_ack(value) or _write_values_equal(value, expected_value):
        return
    raise HomeAssistantError(
        f"Device rejected command to {description} "
        f"(got {value!r}, expected {expected_value!r})"
    )


class E3DCProxy:
    """Proxies requests to pye3dc, takes care of error and async handling."""

    def __init__(
        self, _hass: HomeAssistant, _config: ConfigEntry | dict[str, str | int]
    ) -> None:
        """Initialize E3DC Proxy and connect."""
        # TODO: move to readonly properties
        self.e3dc: E3DC = None
        self.e3dc_config: dict[str, Any] = {}
        self._hass: HomeAssistant = _hass
        self._config: ConfigEntry = _config
        self._host: str
        self._username: str
        self._password: str
        self._rscpkey: str
        self._port: int
        # Last accepted energy counter per key and number of consecutive
        # rejected drops, see _guard_energy_counter.
        self._energy_last: dict[str, float] = {}
        self._energy_drops: dict[str, int] = {}
        self._energy_zero_polls: dict[str, int] = {}

        if isinstance(_config, ConfigEntry):
            self._host = self._config.data.get(CONF_HOST)
            self._username = self._config.data.get(CONF_USERNAME)
            self._password = self._config.data.get(CONF_PASSWORD)
            self._rscpkey = self._config.data.get(CONF_RSCPKEY)
            self._port = self._config.data.get(CONF_PORT, RSCP_PORT)
        else:
            self._host = _config[CONF_HOST]
            self._username = _config[CONF_USERNAME]
            self._password = _config[CONF_PASSWORD]
            self._rscpkey = _config[CONF_RSCPKEY]
            self._port = _config.get(CONF_PORT, RSCP_PORT)

    @e3dc_call
    def connect(self, config: dict[str, Any] | None = None) -> None:
        """Connect to E3DC with an optional device setup."""
        if config is None:
            config = {}

        self.e3dc = ThreadSafeE3DC(
            E3DC.CONNECT_LOCAL,
            username=self._username,
            password=self._password,
            ipAddress=self._host,
            key=self._rscpkey,
            port=self._port,
            configuration=config,
        )

        self.e3dc_config = config

    @e3dc_call
    def disconnect(self) -> None:
        """Disconnect from E3DC if connected."""
        if self.e3dc is None:
            return
        if self.e3dc.rscp.isConnected():
            self.e3dc.disconnect()
        self.e3dc = None

    @e3dc_call
    def get_db_data(self, timestamp: int, timespan_seconds: int) -> dict[str, Any]:
        """Return the statics data for the specified timespan."""
        return self.e3dc.get_db_data_timestamp(timestamp, timespan_seconds, True)

    @e3dc_call
    def get_manual_charge(self) -> dict[str, Any]:
        """Poll manual charging state."""
        data = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_GET_MANUAL_CHARGE, RscpType.NoneType, None),
            keepAlive=True,
        )

        result: dict[str, Any] = {}
        result["active"] = rscpFindTag(data, RscpTag.EMS_MANUAL_CHARGE_ACTIVE)[2]

        # The counter reports the energy charged so far in Wh (verified against a
        # 200 Wh manual charge: the counter ends at ~200 and matches the integrated
        # battery charge power). Convert to kWh and round to Wh, this should prevent
        # negative values in the magnitude of 10^-6, which are probably floating
        # point errors.
        tmp = rscpFindTag(data, RscpTag.EMS_MANUAL_CHARGE_ENERGY_COUNTER)[2]
        result["energy"] = round(tmp / 1000, 3)

        # The timestamp seem to correctly show the UTC Date when manual charging started
        # Not yet enabled, just for reference.
        # self._mydata["manual-charge-start"] = rscpFindTag(
        #     request_data, "EMS_MANUAL_CHARGE_LASTSTART"
        # )[2]

        return result

    @e3dc_call
    def get_power_settings(self) -> dict[str, Any]:
        """Retrieve current power settings."""
        return self.e3dc.get_power_settings(keepAlive=True)

    @e3dc_call
    def get_system_status(self) -> dict[str, Any]:
        """Load E3DC system status flags."""
        return self.e3dc.get_system_status(keepAlive=True)

    @e3dc_call
    def get_saved_errors(self, retries: int = 1) -> dict[str, Any]:
        """Load saved error history from E3DC (EH block).

        Returns:
            Dict with ``count`` and ``errors`` list. Each error contains
            ``msg``, ``code``, ``time``, ``source``, ``type`` and ``cleared``.

        """
        data = self.e3dc.sendRequest(
            (RscpTag.EH_REQ_GET_SAVED_ERRORS, RscpType.NoneType, None),
            retries=retries,
            keepAlive=True,
        )

        errors: list[dict[str, Any]] = []
        for row in _iter_tagged_children(data, RscpTag.EH_PARAM_ROW):
            errors.append(
                {
                    "msg": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_MSG)
                    ),
                    "code": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_CODE)
                    ),
                    "time": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_TIME)
                    ),
                    "source": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_ERR_SRC)
                    ),
                    "type": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_TYPE)
                    ),
                    "cleared": _normalize_rscp_value(
                        _safe_tag_value(row, RscpTag.EH_PARAM_ROW_CLEARED)
                    ),
                }
            )

        return {"count": len(errors), "errors": errors}

    @e3dc_call
    def get_emergency_power_reserve(self, retries: int = 3) -> dict[str, Any]:
        """Load the emergency power reserve, values the E3DC omits are None."""
        data = self.e3dc.sendRequest(
            (RscpTag.SE_REQ_EP_RESERVE, RscpType.NoneType, None),
            retries=retries,
            keepAlive=True,
        )
        return self._parse_emergency_power_reserve(data)

    def _parse_emergency_power_reserve(self, data: Any) -> dict[str, Any]:
        """Extract the reserve in Wh from a SE_EP_RESERVE container.

        SE_PARAM_EP_RESERVE is left out on purpose: it is the share of the
        maximum reserve, not of the battery (5907 of 11814 Wh reads as 50 %).
        """

        def number(tag: RscpTag) -> float | None:
            # Errors come back as strings in place of the value, skip those.
            value = rscpFindTagIndex(data, tag)
            return value if isinstance(value, int | float) else None

        return {
            "energy": number(RscpTag.SE_PARAM_EP_RESERVE_W),
            "max-energy": number(RscpTag.SE_PARAM_EP_RESERVE_MAX_W),
        }

    @e3dc_call
    def get_powermeters(self) -> dict[str, Any]:
        """Load available powermeters from E3DC."""
        return self.e3dc.get_powermeters(keepAlive=True)

    def _resolve_pvi_string_count(
        self, pvi_index: int, used_fallback: int | None
    ) -> int:
        """Return DC string count preferring max over used (#413).

        Some firmwares report ``PVI_USED_STRING_COUNT`` too low while further
        DC inputs still produce. Prefer ``PVI_DC_MAX_STRING_COUNT``; fall back
        to used (from RSCP or pye3dc discovery) if max is missing.
        """
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, pvi_index),
                    (RscpTag.PVI_REQ_DC_MAX_STRING_COUNT, RscpType.NoneType, None),
                    (RscpTag.PVI_REQ_USED_STRING_COUNT, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        max_count = rscpFindTagIndex(req, RscpTag.PVI_DC_MAX_STRING_COUNT)
        if max_count is not None:
            return int(max_count)
        used = rscpFindTagIndex(req, RscpTag.PVI_USED_STRING_COUNT)
        if used is not None:
            return int(used)
        return int(used_fallback or 0)

    @e3dc_call
    def get_pvis(self) -> list[dict[str, Any]]:
        """Load available PV inverters from E3DC.

        Overrides pye3dc's ``strings`` (from ``PVI_USED_STRING_COUNT``) with
        ``PVI_DC_MAX_STRING_COUNT`` when available so all live DC inputs get
        sensors (#413).
        """
        pvis = self.e3dc.get_pvis(keepAlive=True)
        for pvi in pvis:
            pvi["strings"] = self._resolve_pvi_string_count(
                int(pvi["index"]), pvi.get("strings")
            )
        return pvis

    @e3dc_call
    def get_wallbox_ems_settings(self) -> dict[str, Any]:
        """Load wallbox EMS settings."""
        beforeCarMode: int = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_BATTERY_BEFORE_CAR_MODE, keepAlive=True
        )
        batToCarMode: int = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_BATTERY_TO_CAR_MODE, keepAlive=True
        )
        batWBDischargeLimit: int = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL, keepAlive=True
        )
        wbEnforcePowerAssignment: bool = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_WALLBOX_ENFORCE_POWER_ASSIGNMENT, keepAlive=True
        )

        # sendRequestTag may return None if the response could not be parsed,
        # treat this as an error instead of silently reporting wrong states.
        if beforeCarMode is None or batToCarMode is None:
            raise HomeAssistantError(
                "Failed to load wallbox EMS settings, got no data from E3DC"
            )

        result: dict[str, Any] = {}
        result["battery-before-car-mode"] = beforeCarMode != 0
        result["battery-to-car-mode"] = batToCarMode != 0
        result["battery-wallbox-discharge-limit"] = batWBDischargeLimit
        result["wallbox-enforce-power-assignment"] = bool(wbEnforcePowerAssignment)
        return result

    @e3dc_call
    def get_wallbox_data(self, wallbox_index: int) -> dict[str, Any]:
        """Poll current wallbox readings."""
        return self.e3dc.get_wallbox_data(wbIndex=wallbox_index, keepAlive=True)

    @e3dc_call
    def get_wallbox_identification_data(self, wallbox_index: int) -> dict[str, Any]:
        """Get identification data for wallbox with given index."""
        req = self.e3dc.sendRequest(
            (
                "WB_REQ_DATA",
                "Container",
                [
                    ("WB_INDEX", "UChar8", wallbox_index),
                    ("WB_REQ_FIRMWARE_VERSION", "None", None),
                    ("WB_REQ_MAC_ADDRESS", "None", None),
                    ("WB_REQ_DEVICE_NAME", "None", None),
                    ("WB_REQ_SERIAL", "None", None),
                    ("WB_REQ_WALLBOX_TYPE", "None", None),
                    ("WB_REQ_LOWER_CURRENT_LIMIT", "None", None),
                    ("WB_REQ_UPPER_CURRENT_LIMIT", "None", None),
                ],
            ),
            keepAlive=True,
        )

        outObj = {
            "index": rscpFindTagIndex(req, "WB_INDEX"),
        }

        firmware_version = rscpFindTag(req, "WB_FIRMWARE_VERSION")
        if firmware_version is not None:
            outObj["firmwareVersion"] = rscpFindTagIndex(
                firmware_version, "WB_FIRMWARE_VERSION"
            )

        device_name = rscpFindTag(req, "WB_DEVICE_NAME")
        if device_name is not None:
            outObj["deviceName"] = rscpFindTagIndex(device_name, "WB_DEVICE_NAME")

        wallbox_serial = rscpFindTag(req, "WB_SERIAL")
        if wallbox_serial is not None:
            outObj["wallboxSerial"] = rscpFindTagIndex(wallbox_serial, "WB_SERIAL")

        mac_address = rscpFindTag(req, "WB_MAC_ADDRESS")
        if mac_address is not None:
            outObj["macAddress"] = rscpFindTagIndex(mac_address, "WB_MAC_ADDRESS")

        wallbox_type = rscpFindTag(req, "WB_WALLBOX_TYPE")
        if wallbox_type is not None:
            outObj["wallboxType"] = rscpFindTagIndex(wallbox_type, "WB_WALLBOX_TYPE")

        lower_current_limit = rscpFindTag(req, "WB_LOWER_CURRENT_LIMIT")
        if lower_current_limit is not None:
            outObj["lowerCurrentLimit"] = rscpFindTagIndex(
                lower_current_limit, "WB_LOWER_CURRENT_LIMIT"
            )

        upper_current_limit = rscpFindTag(req, "WB_UPPER_CURRENT_LIMIT")
        if upper_current_limit is not None:
            outObj["upperCurrentLimit"] = rscpFindTagIndex(
                upper_current_limit, "WB_UPPER_CURRENT_LIMIT"
            )

        return outObj

    @e3dc_call
    def get_wallbox_diagnostics(
        self, wallbox_index: int, retries: int = 3
    ) -> dict[str, Any]:
        """Get wallbox diagnostic values (errors, warnings, temperatures)."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (RscpTag.WB_REQ_DIAG_ERRORS, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_DIAG_WARNINGS, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_DIAG_TEMP_1, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_DIAG_TEMP_2, RscpType.NoneType, None),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        return {
            "diag_errors": rscpFindTagIndex(req, RscpTag.WB_DIAG_ERRORS),
            "diag_warnings": rscpFindTagIndex(req, RscpTag.WB_DIAG_WARNINGS),
            "diag_temp_1": rscpFindTagIndex(req, RscpTag.WB_DIAG_TEMP_1),
            "diag_temp_2": rscpFindTagIndex(req, RscpTag.WB_DIAG_TEMP_2),
        }

    @e3dc_call
    def get_wallbox_auth_settings(
        self, wallbox_index: int, retries: int = 3
    ) -> dict[str, Any]:
        """Get charge authorization and RFID reader settings for a wallbox."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (RscpTag.WB_REQ_AUTH_REQUIRED, RscpType.NoneType, None),
                    (
                        RscpTag.WB_REQ_RFID_READER_ENABLED,
                        RscpType.NoneType,
                        None,
                    ),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        return {
            "auth_required": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_AUTH_REQUIRED)
            ),
            "rfid_reader_enabled": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_RFID_READER_ENABLED)
            ),
        }

    @e3dc_call
    def _send_wallbox_session_request(
        self, request: tuple[Any, Any, Any], retries: int
    ) -> Any:
        """Send an RSCP session request with standard error translation."""
        return self.e3dc.sendRequest(request, retries=retries, keepAlive=True)

    @e3dc_call
    def get_wallbox_session(
        self, wallbox_index: int, retries: int = 3
    ) -> dict[str, Any]:
        """Get current wallbox session data, including RFID authorization."""
        try:
            req = self._send_wallbox_session_request(
                (RscpTag.WB_REQ_SESSION, RscpType.UChar8, wallbox_index),
                retries,
            )
        except HomeAssistantError:
            # Some wallboxes reject the indexed form; the unscoped request is
            # always answered for wallbox 0.
            if wallbox_index != 0:
                raise
            req = self._send_wallbox_session_request(
                (RscpTag.WB_REQ_SESSION, RscpType.NoneType, None),
                retries,
            )
        return {
            "status": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_STATUS)
            ),
            "auth_type": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_AUTH_TYPE)
            ),
            "auth_data": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_AUTH_DATA)
            ),
            "charged_energy": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_CHARGED_ENERGY)
            ),
            "start_time": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_START_TIME)
            ),
            "active_charge_time": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.WB_SESSION_ACTIVE_CHARGE_TIME)
            ),
        }

    @e3dc_call
    def get_wallbox_phase_data(
        self, wallbox_index: int, retries: int = 3
    ) -> dict[str, Any]:
        """Get per-phase power/energy and the active-phase bitmask of a wallbox."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (RscpTag.WB_REQ_PM_POWER_L1, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_POWER_L2, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_POWER_L3, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_ENERGY_L1, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_ENERGY_L2, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_ENERGY_L3, RscpType.NoneType, None),
                    (RscpTag.WB_REQ_PM_ACTIVE_PHASES, RscpType.NoneType, None),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        return {
            "power_l1": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_POWER_L1), 0
            ),
            "power_l2": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_POWER_L2), 0
            ),
            "power_l3": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_POWER_L3), 0
            ),
            "energy_l1": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_ENERGY_L1), 3
            ),
            "energy_l2": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_ENERGY_L2), 3
            ),
            "energy_l3": self._round_or_none(
                rscpFindTagIndex(req, RscpTag.WB_PM_ENERGY_L3), 3
            ),
            "active_phases": rscpFindTagIndex(req, RscpTag.WB_PM_ACTIVE_PHASES),
        }

    @staticmethod
    def _round_or_none(value: Any, digits: int) -> float | None:
        """Round a numeric RSCP float, or return None for errors/non-numbers."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            return round(float(value), digits)
        except (TypeError, ValueError):
            return None

    @e3dc_call
    def get_peak_shaving_power(self, retries: int = 3) -> Any:
        """Get peak shaving power limit."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_PEAK_SHAVING_POWER,
            retries=retries,
            keepAlive=True,
        )

    @e3dc_call
    def get_used_charge_discharge_limits(self, retries: int = 3) -> dict[str, Any]:
        """Get used charge and discharge limits."""
        return {
            "used-charge-limit": self.e3dc.sendRequestTag(
                RscpTag.EMS_REQ_USED_CHARGE_LIMIT,
                retries=retries,
                keepAlive=True,
            ),
            "used-discharge-limit": self.e3dc.sendRequestTag(
                RscpTag.EMS_REQ_USED_DISCHARGE_LIMIT,
                retries=retries,
                keepAlive=True,
            ),
        }

    @e3dc_call
    def get_max_fuse_power(self, retries: int = 3) -> Any:
        """Get maximum fuse power setting."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_MAX_FUSE_POWER, retries=retries, keepAlive=True
        )

    @e3dc_call
    def get_ep_delay(self, retries: int = 3) -> Any:
        """Get the emergency power delay."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_EP_DELAY, retries=retries, keepAlive=True
        )

    @e3dc_call
    def get_connected_power(self, retries: int = 3) -> Any:
        """Get the connected power setting."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_CONNECTED_POWER, retries=retries, keepAlive=True
        )

    @e3dc_call
    def get_pvi_on_grid(self, pvi_index: int = 0, retries: int = 3) -> dict[str, Any]:
        """Get PVI on-grid status for the given inverter."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, pvi_index),
                    (RscpTag.PVI_REQ_ON_GRID, RscpType.NoneType, None),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        return {
            "on_grid": _sanitize_rscp_value(rscpFindTagIndex(req, RscpTag.PVI_ON_GRID)),
        }

    @e3dc_call
    def get_pvi_apparent_power(
        self, pvi_index: int = 0, retries: int = 3
    ) -> dict[str, Any]:
        """Get PVI apparent power per phase."""
        result: dict[str, Any] = {}
        for phase in range(3):
            req = self.e3dc.sendRequest(
                (
                    RscpTag.PVI_REQ_DATA,
                    RscpType.Container,
                    [
                        (RscpTag.PVI_INDEX, RscpType.Uint16, pvi_index),
                        (RscpTag.PVI_REQ_AC_APPARENTPOWER, RscpType.Uint16, phase),
                    ],
                ),
                retries=retries,
                keepAlive=True,
            )
            result[f"apparent-l{phase + 1}"] = self._pvi_value(
                req, RscpTag.PVI_AC_APPARENTPOWER
            )
        return result

    @e3dc_call
    def get_pvi_ac_energy_all(
        self, pvi_index: int = 0, retries: int = 3
    ) -> dict[str, Any]:
        """Get total AC energy produced per phase for the given inverter."""
        result: dict[str, Any] = {}
        for phase in range(3):
            req = self.e3dc.sendRequest(
                (
                    RscpTag.PVI_REQ_DATA,
                    RscpType.Container,
                    [
                        (RscpTag.PVI_INDEX, RscpType.Uint16, pvi_index),
                        (RscpTag.PVI_REQ_AC_ENERGY_ALL, RscpType.Uint16, phase),
                    ],
                ),
                retries=retries,
                keepAlive=True,
            )
            result[f"energy-l{phase + 1}"] = self._pvi_value(
                req, RscpTag.PVI_AC_ENERGY_ALL
            )
        return result

    @e3dc_call
    def get_dcdc_count(self, retries: int = 3) -> int:
        """Return the number of hardware DC/DC controllers."""
        value = self.e3dc.sendRequestTag(
            RscpTag.DCDC_REQ_COUNT_HW_CONTROLLER, retries=retries, keepAlive=True
        )
        if value is None or isinstance(value, bool):
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @e3dc_call
    def get_dcdc_data(self, dcdc_index: int = 0, retries: int = 3) -> dict[str, Any]:
        """Get DC-DC converter voltages, currents and power metrics."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.DCDC_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.DCDC_INDEX, RscpType.Uint16, dcdc_index),
                    (RscpTag.DCDC_REQ_U_BAT, RscpType.NoneType, None),
                    (RscpTag.DCDC_REQ_U_DCL, RscpType.NoneType, None),
                    (RscpTag.DCDC_REQ_I_BAT, RscpType.NoneType, None),
                    (RscpTag.DCDC_REQ_I_DCL, RscpType.NoneType, None),
                    (RscpTag.DCDC_REQ_P_BAT, RscpType.NoneType, None),
                    (RscpTag.DCDC_REQ_P_DCL, RscpType.NoneType, None),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        result: dict[str, Any] = {}
        result["u_bat"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_U_BAT)
        )
        result["u_dcl"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_U_DCL)
        )
        result["i_bat"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_I_BAT)
        )
        result["i_dcl"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_I_DCL)
        )
        result["p_bat"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_P_BAT)
        )
        result["p_dcl"] = _sanitize_rscp_value(
            rscpFindTagIndex(req, RscpTag.DCDC_P_DCL)
        )
        return result

    @e3dc_call
    def get_battery_cell_voltage_range(
        self, bat_index: int = 0, retries: int = 3
    ) -> dict[str, Any]:
        """Get min/max cell voltages for the given battery pack index."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.BAT_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.BAT_INDEX, RscpType.Uint16, bat_index),
                    (RscpTag.BAT_REQ_MAX_DCB_CELL_VOLTAGE, RscpType.NoneType, None),
                    (RscpTag.BAT_REQ_MIN_DCB_CELL_VOLTAGE, RscpType.NoneType, None),
                ],
            ),
            retries=retries,
            keepAlive=True,
        )
        return {
            "max_cell_voltage": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.BAT_MAX_DCB_CELL_VOLTAGE)
            ),
            "min_cell_voltage": _sanitize_rscp_value(
                rscpFindTagIndex(req, RscpTag.BAT_MIN_DCB_CELL_VOLTAGE)
            ),
        }

    @e3dc_call
    def get_fs_usage(self, retries: int = 3) -> dict[str, Any]:
        """Get filesystem usage information."""
        req = self.e3dc.sendRequest(
            (RscpTag.INFO_REQ_GET_FS_USAGE, RscpType.NoneType, None),
            retries=retries,
            keepAlive=True,
        )
        return {
            "fs_size": rscpFindTagIndex(req, RscpTag.INFO_FS_SIZE),
            "fs_used": rscpFindTagIndex(req, RscpTag.INFO_FS_USED),
            "fs_available": rscpFindTagIndex(req, RscpTag.INFO_FS_AVAILABLE),
            "fs_use_percent": rscpFindTagIndex(req, RscpTag.INFO_FS_USE_PERCENT),
            "inodes": rscpFindTagIndex(req, RscpTag.INFO_INODES),
            "inodes_used": rscpFindTagIndex(req, RscpTag.INFO_INODES_USED),
            "inodes_available": rscpFindTagIndex(req, RscpTag.INFO_INODES_AVAILABLE),
            "inodes_use_percent": rscpFindTagIndex(
                req, RscpTag.INFO_INODES_USE_PERCENT
            ),
        }

    @e3dc_call
    def get_server_online_status(self, retries: int = 3) -> dict[str, Any]:
        """Get server online and system rebooting status."""
        online = self.e3dc.sendRequestTag(
            RscpTag.SRV_REQ_IS_ONLINE, retries=retries, keepAlive=True
        )
        rebooting = self.e3dc.sendRequestTag(
            RscpTag.SYS_REQ_IS_SYSTEM_REBOOTING, retries=retries, keepAlive=True
        )
        return {
            "server_online": online,
            "system_rebooting": rebooting,
        }

    @e3dc_call
    def get_update_status(self, retries: int = 3) -> Any:
        """Get firmware update status."""
        return self.e3dc.sendRequestTag(
            RscpTag.UM_REQ_UPDATE_STATUS, retries=retries, keepAlive=True
        )

    @e3dc_call
    def get_network_info(self, retries: int = 3) -> dict[str, Any]:
        """Get the device IP address used for the network info sensor."""
        return {
            "ip_address": self.e3dc.sendRequestTag(
                RscpTag.INFO_REQ_IP_ADDRESS, retries=retries, keepAlive=True
            )
        }

    @e3dc_call
    def get_batteries(self) -> list[dict[str, Any]]:
        """Return general information about installed batteries."""
        return self.e3dc.get_batteries(keepAlive=True)

    @e3dc_call
    def get_battery_data(self, pack_indices: list[int]) -> list[dict[str, Any]]:
        """Return sensor data for the given battery packs.

        The pack layout comes from get_batteries() and is not scanned again
        here: the E3DC answers every unused pack index with an error, and pye3dc
        closes the connection on each of them.
        """
        return [
            self.e3dc.get_battery_data(batIndex=pack_index, keepAlive=True)
            for pack_index in pack_indices
        ]

    def _pvi_value(self, req: Any, tag: RscpTag) -> float | None:
        """Extract a PVI_VALUE float from a tagged response container."""
        found = rscpFindTag(req, tag)
        if found is None:
            return None
        value = rscpFindTagIndex(found, RscpTag.PVI_VALUE)
        return None if value is None else float(value)

    def _pvi_phase_metrics(self, phase_index: int) -> dict[str, float | None]:
        """Return AC power/voltage/current for one inverter phase (0 = L1)."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_AC_POWER, RscpType.Uint16, phase_index),
                    (RscpTag.PVI_REQ_AC_VOLTAGE, RscpType.Uint16, phase_index),
                    (RscpTag.PVI_REQ_AC_CURRENT, RscpType.Uint16, phase_index),
                ],
            ),
            keepAlive=True,
        )
        return {
            "power": self._pvi_value(req, RscpTag.PVI_AC_POWER),
            "voltage": self._pvi_value(req, RscpTag.PVI_AC_VOLTAGE),
            "current": self._pvi_value(req, RscpTag.PVI_AC_CURRENT),
        }

    def _pvi_aux_metrics(self) -> dict[str, Any]:
        """Return AC frequency, modes and PVI temperatures for the first inverter."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_AC_FREQUENCY, RscpType.NoneType, None),
                    (RscpTag.PVI_REQ_SYSTEM_MODE, RscpType.NoneType, None),
                    (RscpTag.PVI_REQ_POWER_MODE, RscpType.NoneType, None),
                    (RscpTag.PVI_REQ_TEMPERATURE_COUNT, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        result: dict[str, Any] = {
            "pvi-frequency": self._pvi_value(req, RscpTag.PVI_AC_FREQUENCY),
            "pvi-system-mode": rscpFindTagIndex(req, RscpTag.PVI_SYSTEM_MODE),
            "pvi-power-mode": rscpFindTagIndex(req, RscpTag.PVI_POWER_MODE),
        }
        temp_count = rscpFindTagIndex(req, RscpTag.PVI_TEMPERATURE_COUNT)
        count = int(temp_count or 0)
        for temp_index in range(count):
            temp_req = self.e3dc.sendRequest(
                (
                    RscpTag.PVI_REQ_DATA,
                    RscpType.Container,
                    [
                        (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                        (RscpTag.PVI_REQ_TEMPERATURE, RscpType.Uint16, temp_index),
                    ],
                ),
                keepAlive=True,
            )
            # 1-based sensor numbers for entity keys.
            result[f"pvi-temperature-{temp_index + 1}"] = self._pvi_value(
                temp_req, RscpTag.PVI_TEMPERATURE
            )
        return result

    @e3dc_call
    def get_pvi_temperature_count(self) -> int:
        """Return number of PVI temperature sensors on the first inverter."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_TEMPERATURE_COUNT, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        temp_count = rscpFindTagIndex(req, RscpTag.PVI_TEMPERATURE_COUNT)
        return int(temp_count or 0)

    def _pvi_string_metrics(self, string_index: int) -> dict[str, float | None]:
        """Return DC power/voltage/current/energy for one PV string (0 = first)."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_DC_POWER, RscpType.Uint16, string_index),
                    (RscpTag.PVI_REQ_DC_VOLTAGE, RscpType.Uint16, string_index),
                    (RscpTag.PVI_REQ_DC_CURRENT, RscpType.Uint16, string_index),
                    (
                        RscpTag.PVI_REQ_DC_STRING_ENERGY_ALL,
                        RscpType.Uint16,
                        string_index,
                    ),
                ],
            ),
            keepAlive=True,
        )

        def _value(tag: RscpTag, digits: int) -> float | None:
            found = rscpFindTag(req, tag)
            if found is None:
                return None
            value = rscpFindTagIndex(found, RscpTag.PVI_VALUE)
            if value is None:
                return None
            # Round float32 RSCP noise so history/automations stay clean
            # (UI already uses suggested_display_precision).
            return round(float(value), digits)

        return {
            "power": _value(RscpTag.PVI_DC_POWER, 0),
            "voltage": _value(RscpTag.PVI_DC_VOLTAGE, 1),
            "current": _value(RscpTag.PVI_DC_CURRENT, 2),
            "energy": _value(RscpTag.PVI_DC_STRING_ENERGY_ALL, 0),
        }

    def pvi_string_count(self) -> int:
        """Return DC string count of the first PVI (0 if unknown).

        Uses the value stored by :meth:`get_pvis`, which prefers max DC
        string count over used-string count (#413).
        """
        pvis = getattr(self.e3dc, "pvis", None) or []
        if not pvis:
            return 0
        return int(pvis[0].get("strings") or 0)

    @e3dc_call
    def get_pvi_strings_data(self) -> dict[str, Any]:
        """Poll DC metrics for each PV string/tracker on the first PVI."""
        result: dict[str, Any] = {}
        for string_index in range(self.pvi_string_count()):
            metrics = self._pvi_string_metrics(string_index)
            # 1-based string numbers for entity keys (String 1 / String 2).
            prefix = f"pvi-string-{string_index + 1}"
            for metric, value in metrics.items():
                result[f"{prefix}-{metric}"] = value
        return result

    # Phase energy readings within this many Wh of zero are suspicious for
    # increasing counters (the E3DC reports 0 or 1 Wh for a single phase on
    # some polls).
    ENERGY_PHASE_INVALID_WH = 1.0
    # Without a previous value (first polls after a restart), a near-zero
    # phase reading is only accepted once it repeated this many times, so an
    # unused phase becomes available while a single-poll glitch does not.
    ENERGY_ZERO_CONFIRM_POLLS = 3
    # A new counter value below this share of the previous one is a reset for
    # Home Assistant's total_increasing state class, so it is guarded.
    ENERGY_RESET_RATIO = 0.9
    # Number of consecutive polls such a drop must persist before it is
    # accepted as a genuine counter reset (about 2 minutes at 10 s).
    ENERGY_DROP_TOLERANCE = 12

    def _guard_energy_counter(self, key: str, value: float | None) -> float | None:
        """Suppress readings that Home Assistant would book as a meter reset.

        For state class total_increasing, Home Assistant treats a value below
        90 % of the previous one as a meter reset and books the whole counter
        again as consumption. The E3DC occasionally reports such a dip for a
        single poll. Report it as unknown instead, which the recorder ignores,
        and accept a lower value only once it persisted, as a real reset
        would. Smaller decreases (e.g. slow reverse flow) pass unchanged.
        """
        if value is None:
            return None
        last = self._energy_last.get(key)
        if last is not None and last > 0 and value < last * self.ENERGY_RESET_RATIO:
            drops = self._energy_drops.get(key, 0) + 1
            self._energy_drops[key] = drops
            if drops < self.ENERGY_DROP_TOLERANCE:
                _LOGGER.debug(
                    "Ignoring energy counter drop for %s: %s -> %s (%s/%s)",
                    key,
                    last,
                    value,
                    drops,
                    self.ENERGY_DROP_TOLERANCE,
                )
                return None
            _LOGGER.warning(
                "Energy counter %s stayed lower (%s -> %s), accepting as reset",
                key,
                last,
                value,
            )
        self._energy_drops[key] = 0
        self._energy_last[key] = value
        return value

    def _guard_phase_energy(self, key: str, value: float | None) -> float | None:
        """Guard one phase energy counter, including the first polls.

        A near-zero reading right after a restart cannot be compared with a
        previous value. It is reported as unknown until it repeated
        ENERGY_ZERO_CONFIRM_POLLS times (an unused phase), so a single-poll
        glitch never reaches the recorder. All other readings go through
        _guard_energy_counter.
        """
        if value is None:
            return None
        if (
            self._energy_last.get(key) is None
            and abs(value) <= self.ENERGY_PHASE_INVALID_WH
        ):
            polls = self._energy_zero_polls.get(key, 0) + 1
            self._energy_zero_polls[key] = polls
            if polls < self.ENERGY_ZERO_CONFIRM_POLLS:
                return None
        self._energy_zero_polls[key] = 0
        return self._guard_energy_counter(key, value)

    @e3dc_call
    def get_powermeters_data(self) -> dict[str, Any]:
        """Poll powermeters and derive per-phase grid/inverter/house metrics."""
        data = self.e3dc.get_powermeters_data(keepAlive=True)
        result: dict[str, Any] = {}
        phases = ("L1", "L2", "L3")
        grid = dict.fromkeys(phases, 0.0)
        grid_energy: dict[str, float | None] = dict.fromkeys(phases)
        grid_voltage: dict[str, float | None] = dict.fromkeys(phases)
        additional = dict.fromkeys(phases, 0.0)

        # Process and aggregate the data for each found powermeter
        for meter in data:
            # TODO: Rewrite the config so that we can index into it.
            for config in self.e3dc_config["powermeters"]:
                if meter["index"] != config["index"]:
                    continue

                sign = -1 if config["negate-measure"] else 1
                power = {phase: sign * meter["power"][phase] for phase in phases}
                energy = meter.get("energy") or {}

                if meter["type"] == PowermeterType.PM_TYPE_ROOT.value:
                    grid = power
                    for phase in phases:
                        raw = energy.get(phase)
                        grid_energy[phase] = None if raw is None else float(raw)
                    voltage = meter.get("voltage") or {}
                    for phase in phases:
                        raw = voltage.get(phase)
                        grid_voltage[phase] = None if raw is None else float(raw)
                    continue

                result[config["key"]] = sum(power.values())
                increasing = (
                    config.get("total-state-class") == SensorStateClass.TOTAL_INCREASING
                )
                phase_energy: dict[str, float | None] = {}
                for phase in phases:
                    raw = energy.get(phase)
                    value = None if raw is None else sign * float(raw)
                    if increasing:
                        value = self._guard_phase_energy(
                            f"{config['key']}-energy-{phase.lower()}", value
                        )
                    phase_energy[phase] = value
                # TODO: Store the total key in the config as well.
                # The phases are guarded already, so the total only drops when
                # a phase reset was accepted. A sum over the remaining phases
                # would make the total drop, so any unknown phase blocks it.
                if any(value is None for value in phase_energy.values()):
                    total = None
                else:
                    total = sum(phase_energy.values())
                result[config["key"] + "-total"] = total
                voltage = meter.get("voltage") or {}
                for phase in phases:
                    additional[phase] += power[phase]
                    key = phase.lower()
                    result[f"{config['key']}-{key}"] = power[phase]
                    raw_voltage = voltage.get(phase)
                    result[f"{config['key']}-voltage-{key}"] = (
                        None if raw_voltage is None else float(raw_voltage)
                    )
                    result[f"{config['key']}-energy-{key}"] = phase_energy[phase]

        for index, phase in enumerate(phases):
            metrics = self._pvi_phase_metrics(index)
            key = phase.lower()
            power = metrics["power"]
            pvi_power = 0.0 if power is None else power
            result[f"grid-{key}"] = grid[phase]
            result[f"grid-energy-{key}"] = grid_energy[phase]
            result[f"grid-voltage-{key}"] = grid_voltage[phase]
            result[f"pvi-{key}"] = pvi_power
            result[f"pvi-voltage-{key}"] = metrics["voltage"]
            result[f"pvi-current-{key}"] = metrics["current"]
            result[f"house-{key}"] = pvi_power + grid[phase] + additional[phase]

        result.update(self._pvi_aux_metrics())
        return result

    @e3dc_call
    def get_software_version(self) -> str:
        """Return the current software version of the E3DC."""
        return self.e3dc.sendRequestTag(RscpTag.INFO_REQ_SW_RELEASE, keepAlive=True)

    @e3dc_call
    def get_emergency_power_status(self) -> dict[str, Any]:
        """Return EMS emergency power status (Modbus register 40084 equivalent)."""
        status = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_EMERGENCY_POWER_STATUS, keepAlive=True
        )
        return {
            "emergency-power-status": status,
            "emergency-power-numeric-status": status,
        }

    @e3dc_call
    def get_sgready_state(self) -> dict[str, Any]:
        """Return the current SG Ready state of the E3DC."""

        result_data = self.e3dc.sendRequest(
            (
                "SGR_REQ_DATA",
                "Container",
                [
                    ("SGR_INDEX", RscpType.Uint16, 0),
                    ("SGR_REQ_STATE", RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        result: dict[str, Any] = {}
        result["sgready-active"] = rscpFindTag(result_data, RscpTag.SGR_AKTIV)[2]
        sgready_state = rscpFindTag(result_data, RscpTag.SGR_STATE)[2]
        result["sgready-state"] = sgready_state
        result["sgready-numeric-state"] = sgready_state

        return result

    @e3dc_call
    def get_time(self) -> int:
        """Get current local timestamp."""
        return self.e3dc.sendRequestTag(RscpTag.INFO_REQ_TIME, keepAlive=True)

    @e3dc_call
    def get_timeutc(self) -> int:
        """Get current local timestamp."""
        return self.e3dc.sendRequestTag(RscpTag.INFO_REQ_UTC_TIME, keepAlive=True)

    @e3dc_call
    def get_timezone(self) -> str:
        """Load the E3DC Timezone."""
        return self.e3dc.sendRequestTag(RscpTag.INFO_REQ_TIME_ZONE, keepAlive=True)

    @e3dc_call
    def poll(self) -> dict[str, Any]:
        """Poll E3DC current state."""
        result: dict[str, Any] = self.e3dc.poll(keepAlive=True)

        return result

    @e3dc_call
    def start_manual_charge(self, charge_amount_wh: int) -> None:
        """Initiate the manual charging process, zero will stop charging."""
        result_data = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_START_MANUAL_CHARGE, RscpType.Uint32, charge_amount_wh),
            keepAlive=True,
        )
        result: bool = result_data[2]

        if not result:
            _LOGGER.warning("Manual charging could not be activated")

    @e3dc_call
    def set_wallbox_sun_mode(self, enabled: bool, wallbox_index: int) -> None:
        """Set wallbox charging mode to sun mode on/off.

        Args:
            enabled(bool): the desired state True = sun mode enabled, False = sun mode disabled
            wallbox_index (Optional[int]): index of the requested wallbox,

        Returns:
            nothing

        """
        result: bool = self.e3dc.set_wallbox_sunmode(
            enable=enabled, wbIndex=wallbox_index, keepAlive=True
        )
        if not result:
            raise HomeAssistantError("Failed to set wallbox to sun mode %s", enabled)

    @e3dc_call
    def set_wallbox_schuko(self, enabled: bool, wallbox_index: int) -> None:
        """Set wallbox power outlet (schuko) to on/off.

        Args:
            enabled(bool): the desired state True = on, False = off
            wallbox_index (Optional[int]): index of the requested wallbox,

        Returns:
            nothing

        """
        result: bool = self.e3dc.set_wallbox_schuko(
            enable=enabled, wbIndex=wallbox_index, keepAlive=True
        )
        if not result:
            raise HomeAssistantError("Failed to set wallbox schuko to %s", enabled)

    @e3dc_call
    def toggle_wallbox_charging(self, wallbox_index: int) -> None:
        """Toggle charging of the wallbox.

        Args:
            wallbox_index (Optional[int]): index of the requested wallbox,

        Returns:
            nothing

        """
        result: bool = self.e3dc.toggle_wallbox_charging(
            wbIndex=wallbox_index, keepAlive=True
        )
        if not result:
            raise HomeAssistantError("Failed to toggle wallbox charging")

    @e3dc_call
    def toggle_wallbox_phases(self, wallbox_index: int) -> None:
        """Toggle the phases of wallbox charging between 1 and 3 phases.

           Only works if "Phasen" in the portal/device is not set to Auto.

        Args:
            wallbox_index (Optional[int]): index of the requested wallbox,

        Returns:
            nothing

        """
        result: bool = self.e3dc.toggle_wallbox_phases(
            wbIndex=wallbox_index, keepAlive=True
        )
        if not result:
            raise HomeAssistantError("Failed to toggle wallbox phases")

    @e3dc_call
    def set_wallbox_max_charge_current(
        self, max_charge_current: int, wallbox_index: int
    ) -> bool:
        """Set the maximum charge current of the wallbox via RSCP protocol locally.

        Args:
            max_charge_current (int): maximum allowed charge current in A
            wallbox_index (Optional[int]): index of the requested wallbox

        Returns:
            True if success (wallbox has understood the request, but might have clipped the value)
            False if error

        """
        _LOGGER.debug(
            "Wallbox %s: Setting max_charge_current to %s",
            wallbox_index,
            max_charge_current,
        )

        return self.e3dc.set_wallbox_max_charge_current(
            max_charge_current=max_charge_current, wbIndex=wallbox_index, keepAlive=True
        )

    @e3dc_call
    def set_battery_before_car_mode(self, mode: bool) -> bool:
        """Set the battery before car mode."""
        _LOGGER.debug("Setting battery before car mode to %s", mode)
        if mode:
            _LOGGER.debug(
                "Charging priority is battery, so we need to disable battery to car mode."
            )
            battocar = self.set_battery_to_car_mode(False)
            if battocar is True:
                raise HomeAssistantError(
                    "Failed to disable battery to car mode: Cannot set battery before car mode"
                )

        result = self.e3dc.sendRequest(
            (
                RscpTag.EMS_REQ_SET_BATTERY_BEFORE_CAR_MODE,
                RscpType.UChar8,
                1 if mode else 0,
            ),
            keepAlive=True,
        )
        if result[2] == 255:
            raise HomeAssistantError(
                "Failed to set battery before car mode, invalid operation."
            )
        return False if result[2] == 0 else True

    @e3dc_call
    def set_battery_to_car_mode(self, mode: bool) -> bool:
        """Set the battery to car mode."""
        _LOGGER.debug("Setting battery to car mode to %s", mode)
        result = self.e3dc.sendRequest(
            (
                RscpTag.EMS_REQ_SET_BATTERY_TO_CAR_MODE,
                RscpType.UChar8,
                1 if mode else 0,
            ),
            keepAlive=True,
        )
        if result[2] == 255:
            raise HomeAssistantError(
                "Failed to set battery to car mode, invalid operation."
            )
        return False if result[2] == 0 else True

    @e3dc_call
    def set_battery_wallbox_discharge_limit(self, limit: int) -> int:
        """Set the battery wallbox discharge limit, returns the value E3DC reports back."""
        # We don't get a sensible result here, E3DC returns the value
        # EMS_SET_BATTERY_BEFORE_CAR_MODE instead, which does not help us.
        # Thus, we need to query it afterwards.
        _LOGGER.debug("Setting battery wallbox discharge limit to %s", limit)
        self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_WB_DISCHARGE_BAT_UNTIL, RscpType.Uint32, limit),
            keepAlive=True,
        )
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_WB_DISCHARGE_BAT_UNTIL, keepAlive=True
        )

    @e3dc_call
    def set_wallbox_enforce_power_assignment(self, enforce: bool) -> bool:
        """Set the wallbox enforce power assignment mode."""
        _LOGGER.debug("Setting wallbox enforce power assignment to %s", enforce)
        result = self.e3dc.sendRequest(
            (
                RscpTag.EMS_REQ_SET_WALLBOX_ENFORCE_POWER_ASSIGNMENT,
                RscpType.Bool,
                enforce,
            ),
            keepAlive=True,
        )
        return result[2]

    @e3dc_call
    def set_power_limits(
        self,
        enable: bool,
        max_charge: int | None = None,
        max_discharge: int | None = None,
    ) -> None:
        """Set or clear power limits."""
        if not enable:
            result: int = self.e3dc.set_power_limits(False, None, None, None, True)
        else:
            power_settings: list[tuple[RscpTag, RscpType, bool | int]] = [
                (RscpTag.EMS_POWER_LIMITS_USED, RscpType.Bool, True)
            ]
            if max_discharge is not None:
                power_settings.append(
                    (
                        RscpTag.EMS_MAX_DISCHARGE_POWER,
                        RscpType.Uint32,
                        max_discharge,
                    )
                )
            if max_charge is not None:
                power_settings.append(
                    (
                        RscpTag.EMS_MAX_CHARGE_POWER,
                        RscpType.Uint32,
                        max_charge,
                    )
                )

            res = self.e3dc.sendRequest(
                (
                    RscpTag.EMS_REQ_SET_POWER_SETTINGS,
                    RscpType.Container,
                    power_settings,
                ),
                keepAlive=True,
            )

            # Aggregate all return codes: -1 error, 1 nonoptimal, 0 success.
            result = 0
            for response_item in res[2]:
                if response_item[2] == -1:
                    result = -1
                elif response_item[2] == 1 and result == 0:
                    result = 1

        if result == -1:
            raise HomeAssistantError("Failed to clear power limits")
        if result == 1:
            _LOGGER.warning("The given power limits are not optimal, continuing anyway")

    @e3dc_call
    def set_powersave(self, enabled: bool) -> None:
        """Set powersaving flag."""
        # The call would normally return the new state, however, various e3dc's
        # react differently here, my E3DC does not work as the way e3dc lib is
        # implemented, so so far we ignore the return value. If the change was
        # unsuccessful, the next polling cycle will reset this to the actual
        # value.
        # TODO: Find a way to deal with the powersaving api
        self.e3dc.set_powersave(enabled, True)

    @e3dc_call
    def set_weather_regulated_charge(self, enabled: bool) -> None:
        """Set weather regulated charging flag."""
        # The call would normally return the new state, however, various e3dc's
        # react differently here, my E3DC does not work as the way e3dc lib is
        # implemented, so so far we ignore the return value. If the change was
        # unsuccessful, the next polling cycle will reset this to the actual
        # value.
        # TODO: Find a way to deal with the weather regulation api
        self.e3dc.set_weather_regulated_charge(enabled, True)

    @e3dc_call
    def set_emergency_power_reserve(self, energy_wh: int) -> dict[str, Any]:
        """Set the emergency power reserve in Wh.

        The E3DC answers with a SE_EP_RESERVE container holding the new reserve,
        but without the maximum.

        Raises:
            HomeAssistantError: If the E3DC does not report the reserve back.

        """
        _LOGGER.debug("Setting emergency power reserve to %s Wh", energy_wh)
        data = self.e3dc.sendRequest(
            (
                RscpTag.SE_REQ_SET_EP_RESERVE,
                RscpType.Container,
                [
                    (RscpTag.SE_PARAM_INDEX, RscpType.Uint32, 0),
                    (RscpTag.SE_PARAM_EP_RESERVE_W, RscpType.Float32, float(energy_wh)),
                ],
            ),
            keepAlive=True,
        )
        result = self._parse_emergency_power_reserve(data)
        if result["energy"] is None:
            raise HomeAssistantError(f"Failed to set emergency power reserve: {data}")
        return result

    @e3dc_call
    def get_power_mode(self) -> int:
        """Load the E3DC power mode."""
        data = self.e3dc.sendRequestTag(RscpTag.EMS_REQ_MODE, keepAlive=True)
        return data

    @e3dc_call
    def set_power_mode(self, mode: int = 0, value: int = 0, retries: int = 3) -> int:
        """Set the E3DC power mode and value.

        ``retries`` is passed to pye3dc, which retries immediately. A rejection
        with RSCP_ERR_ALREADY_IN_USE is raised as E3DCAlreadyInUseError, so the
        caller can retry with a delay.
        """
        request = (
            RscpTag.EMS_REQ_SET_POWER,
            RscpType.Container,
            [
                (
                    RscpTag.EMS_REQ_SET_POWER_MODE,
                    RscpType.UChar8,
                    mode if mode is not None else 0,
                ),
                (
                    RscpTag.EMS_REQ_SET_POWER_VALUE,
                    RscpType.Int32,
                    value if value is not None else 0,
                ),
            ],
        )

        data = self.e3dc.sendRequest(request, retries=retries, keepAlive=True)
        return rscpFindTag(data, RscpTag.EMS_SET_POWER)[2]

    @e3dc_call
    def get_remote_control_ip(self, keepAlive: bool = False) -> str | None:
        """Get the E3DC remote control IP."""
        data = self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_IP_REMOTE_CONTROL,
            keepAlive=keepAlive,
        )

        return data if data != "" else None

    @e3dc_call
    def get_ip_address(self, keepAlive: bool = False) -> str:
        """Get the E3DC IP address."""
        data = self.e3dc.sendRequestTag(
            RscpTag.INFO_REQ_IP_ADDRESS,
            keepAlive=keepAlive,
        )

        return rscpFindTag(data, RscpTag.INFO_IP_ADDRESS)[2]

    # ── Configuration read-back values ──────────────────────────────────

    @e3dc_call
    def get_error_buzzer_enabled(self) -> Any:
        """Get the error buzzer flag."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_ERROR_BUZZER_ENABLED, keepAlive=True
        )

    @e3dc_call
    def get_battery_training_mode(self) -> Any:
        """Get the battery training-mode flag of the first battery."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.BAT_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.BAT_INDEX, RscpType.Uint16, 0),
                    (RscpTag.BAT_REQ_TRAINING_MODE, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        return rscpFindTagIndex(req, RscpTag.BAT_TRAINING_MODE)

    @e3dc_call
    def get_pvi_device_silence(self) -> Any:
        """Get the PVI device-silence flag of the first inverter."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_DEVICE_SILENCE, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        return rscpFindTagIndex(req, RscpTag.PVI_DEVICE_SILENCE)

    @e3dc_call
    def get_ep_wallbox_allow(self) -> Any:
        """Get whether wallbox is allowed during emergency power."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_GET_EP_WALLBOX_ALLOW, keepAlive=True
        )

    @e3dc_call
    def get_regulator_mode(self) -> Any:
        """Get the regulator mode."""
        return self.e3dc.sendRequestTag(RscpTag.EMS_REQ_REGULATOR_MODE, keepAlive=True)

    @e3dc_call
    def get_supported_regulator_modes(self) -> Any:
        """Get the bitmask of supported regulator modes."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_SUPPORTED_REGULATOR_MODES, keepAlive=True
        )

    @e3dc_call
    def get_regulator_strategy(self) -> Any:
        """Get the regulator strategy."""
        return self.e3dc.sendRequestTag(
            RscpTag.EMS_REQ_REGULATOR_STRATEGY, keepAlive=True
        )

    @e3dc_call
    def get_wallbox_auto_phase_switch(self, wallbox_index: int) -> Any:
        """Get whether automatic phase switching is enabled for a wallbox."""
        req = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (RscpTag.WB_REQ_AUTO_PHASE_SWITCH_ENABLED, RscpType.NoneType, None),
                ],
            ),
            keepAlive=True,
        )
        return rscpFindTagIndex(req, RscpTag.WB_AUTO_PHASE_SWITCH_ENABLED)

    # ── Configuration setters ───────────────────────────────────────────

    @e3dc_call
    def set_peak_shaving_power(self, power: int) -> None:
        """Set peak shaving power limit."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_PEAK_SHAVING_POWER, RscpType.Uint32, power),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_PEAK_SHAVING_POWER,),
            power,
            "set peak shaving power",
        )

    @e3dc_call
    def set_ep_delay(self, delay: int) -> None:
        """Set the emergency power delay in seconds."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_EP_DELAY, RscpType.UChar8, delay),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_EP_DELAY,),
            delay,
            "set emergency power delay",
        )

    @e3dc_call
    def set_regulator_mode(self, mode: int) -> None:
        """Set the regulator mode."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_REGULATOR_MODE, RscpType.Uint32, mode),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_REGULATOR_MODE,),
            mode,
            "set regulator mode",
        )

    @e3dc_call
    def set_regulator_strategy(self, strategy: int) -> None:
        """Set the regulator strategy."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_REGULATOR_STRATEGY, RscpType.Uint32, strategy),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_REGULATOR_STRATEGY,),
            strategy,
            "set regulator strategy",
        )

    @e3dc_call
    def set_generator_mode(self, mode: int) -> None:
        """Set the generator mode (1 = stop/normal operation, 2 = manual start)."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_GENERATOR_MODE, RscpType.Uint32, mode),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_GENERATOR_MODE,),
            mode,
            "set generator mode",
        )

    @e3dc_call
    def set_error_buzzer_enabled(self, enabled: bool) -> None:
        """Enable or disable the error buzzer."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_ERROR_BUZZER_ENABLED, RscpType.Bool, enabled),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_ERROR_BUZZER_ENABLED,),
            enabled,
            "set error buzzer",
        )

    @e3dc_call
    def set_pvi_device_silence(self, silent: bool) -> None:
        """Enable or disable PVI device silence (relay clicking)."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_SET_DEVICE_SILENCE, RscpType.Bool, silent),
                ],
            ),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.PVI_DEVICE_SILENCE,),
            silent,
            "set PVI device silence",
        )

    @e3dc_call
    def set_battery_training_mode(self, enabled: bool) -> None:
        """Enable or disable battery training mode."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.BAT_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.BAT_INDEX, RscpType.Uint16, 0),
                    (RscpTag.BAT_REQ_SET_TRAINING_MODE, RscpType.Bool, enabled),
                ],
            ),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.BAT_TRAINING_MODE,),
            enabled,
            "set battery training mode",
        )

    @e3dc_call
    def set_ep_wallbox_allow(self, allow: bool) -> None:
        """Set whether wallbox is allowed during emergency power."""
        result = self.e3dc.sendRequest(
            (RscpTag.EMS_REQ_SET_EP_WALLBOX_ALLOW, RscpType.Bool, allow),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.EMS_SET_EP_WALLBOX_ALLOW,),
            allow,
            "set EP wallbox allow",
        )

    @e3dc_call
    def set_wallbox_auto_phase_switch(self, enabled: bool, wallbox_index: int) -> None:
        """Enable or disable automatic phase switching for a wallbox."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (
                        RscpTag.WB_REQ_SET_AUTO_PHASE_SWITCH_ENABLED,
                        RscpType.Bool,
                        enabled,
                    ),
                ],
            ),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (
                RscpTag.WB_AUTO_PHASE_SWITCH_ENABLED,
                RscpTag.WB_SET_AUTO_PHASE_SWITCH_ENABLED,
            ),
            enabled,
            "set wallbox auto phase switch",
        )

    @e3dc_call
    def set_wallbox_auth_required(self, enabled: bool, wallbox_index: int) -> None:
        """Enable or disable charge authorization for a wallbox."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (RscpTag.WB_REQ_SET_AUTH_REQUIRED, RscpType.Bool, enabled),
                ],
            ),
            keepAlive=True,
        )
        # The response tag is a success flag, independent of the requested
        # value: True acknowledges the write, False rejects it.
        _validate_write_response(
            result,
            (RscpTag.WB_SET_AUTH_REQUIRED,),
            True,
            "set wallbox charge authorization",
        )

    @e3dc_call
    def set_wallbox_rfid_reader_enabled(
        self, enabled: bool, wallbox_index: int
    ) -> None:
        """Enable or disable the RFID reader of a wallbox."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.WB_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.WB_INDEX, RscpType.UChar8, wallbox_index),
                    (
                        RscpTag.WB_REQ_SET_RFID_READER_ENABLED,
                        RscpType.Bool,
                        enabled,
                    ),
                ],
            ),
            keepAlive=True,
        )
        # The response tag is a success flag, independent of the requested
        # value: True acknowledges the write, False rejects it.
        _validate_write_response(
            result,
            (RscpTag.WB_SET_RFID_READER_ENABLED,),
            True,
            "set wallbox RFID reader",
        )

    @e3dc_call
    def set_pvi_derate_to_power(self, power: int) -> None:
        """Derate the PVI to a specific power limit."""
        result = self.e3dc.sendRequest(
            (
                RscpTag.PVI_REQ_DATA,
                RscpType.Container,
                [
                    (RscpTag.PVI_INDEX, RscpType.Uint16, 0),
                    (RscpTag.PVI_REQ_DERATE_TO_POWER, RscpType.Uint32, power),
                ],
            ),
            keepAlive=True,
        )
        _validate_write_response(
            result,
            (RscpTag.PVI_DERATE_TO_POWER,),
            power,
            "set PVI derate power",
        )
