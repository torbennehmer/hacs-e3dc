"""Coordinator for E3DC integration."""

import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
import logging
import math
from time import time
from typing import Any, Final, TypedDict, cast
import pytz
import re

from e3dc._rscpTags import PowermeterType

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback, Event
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util.dt import start_of_local_day
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.components.sensor import SensorStateClass
from homeassistant.util.event_type import EventType

from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
)

from custom_components.e3dc_rscp.utils import (
    initialize_farm_controller_flow_if_needed,
    async_register_device,
    finite_float_or_none,
)

from .const import (
    CONF_RSCPKEY,
    CONF_CREATE_BATTERY_DEVICES,
    CONF_SCAN_INTERVAL,
    DEFAULT_CREATE_BATTERY_DEVICES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MAX_WALLBOXES_POSSIBLE,
    MIN_SCAN_INTERVAL,
    PowerMode,
    SetPowerMode,
)

from .db_history import (
    db_history_window,
    encode_db_timestamp,
    next_month_start,
    next_year_start,
)
from .e3dc_proxy import (
    E3DCAlreadyInUseError,
    E3DCFeatureUnsupportedError,
    E3DCProxy,
)
from .battery_manager import E3DCBatteryManager, E3DCBattery, E3DCBatteryPack

_LOGGER = logging.getLogger(__name__)
_STAT_REFRESH_INTERVAL = 60
_EH_REFRESH_INTERVAL = 300
_MEDIUM_REFRESH_INTERVAL = 60
_SLOW_REFRESH_INTERVAL = 300
_EMERGENCY_POWER_RESERVE_REFRESH_INTERVAL = 60
_CAPABILITY_RETRY_BASE_INTERVAL = 60
_MAX_CAPABILITY_RETRIES = 3
_MAX_CAPABILITY_RETRY_INTERVAL = 900
UPDATE_STATUS_MAP: Final[dict[int, str]] = {
    0: "idle",
    1: "checking",
    2: "updating-modules",
    3: "updating-hardware",
}
UPDATE_STATUS_OPTIONS: Final[tuple[str, ...]] = tuple(UPDATE_STATUS_MAP.values())

SESSION_STATUS_MAP: Final[dict[int, str]] = {
    0: "charging",
    1: "not-charging",
    2: "waiting-for-pv",
    3: "waiting-for-authentication",
    4: "finished-charged",
    5: "finished-did-not-charge",
    6: "error",
    7: "unauthorized",
    8: "emergency-exit",
    9: "unknown",
}
SESSION_STATUS_OPTIONS: Final[tuple[str, ...]] = tuple(SESSION_STATUS_MAP.values())

SESSION_AUTH_TYPE_MAP: Final[dict[int, str]] = {
    0: "none",
    1: "rfid",
    2: "qr-code",
    3: "ocpp",
}
SESSION_AUTH_TYPE_OPTIONS: Final[tuple[str, ...]] = tuple(
    SESSION_AUTH_TYPE_MAP.values()
)


def _map_update_status(value: Any) -> str | None:
    """Map raw E3DC update status values to enum state keys."""
    if isinstance(value, bool):
        return None
    try:
        code = int(value)
    except (TypeError, ValueError):
        return None
    return UPDATE_STATUS_MAP.get(code)


def _map_session_code(value: Any, mapping: dict[int, str]) -> str | None:
    """Map a numeric RSCP session code to its enum state key."""
    if value is None or isinstance(value, bool):
        return None
    try:
        code = int(value)
    except (TypeError, ValueError):
        return None
    return mapping.get(code)


def _map_session_status(value: Any) -> str | None:
    """Map the raw wallbox session status to its enum state key."""
    if value is None or isinstance(value, bool):
        return None
    try:
        code = int(value)
    except (TypeError, ValueError):
        return None
    return SESSION_STATUS_MAP.get(code, "unknown")


def _map_session_auth_type(value: Any) -> str | None:
    """Map the raw wallbox session authorization type to its state key."""
    return _map_session_code(value, SESSION_AUTH_TYPE_MAP)


def _session_start_from_ms(value: Any) -> datetime | None:
    """Convert an RSCP millisecond timestamp to an aware datetime."""
    if (
        value is None
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _session_duration_from_ms(value: Any) -> float | None:
    """Convert an RSCP millisecond duration to seconds."""
    if (
        value is None
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        return None
    return round(float(value) / 1000.0, 2)


def _parse_fs_usage_percent(value: Any) -> int | float | None:
    """Parse the filesystem usage value returned as text like ``"36%"``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            text = text[:-1].strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _capability_value_valid(value: Any) -> bool:
    """Return True if a capability probe returned a usable value.

    Unsupported RSCP tags may return placeholder values such as subnormal
    floats (e.g. ``2.8e-43``) instead of an error. Treat those as unsupported.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(number):
            return False
        if number != 0.0 and abs(number) < 1e-6:
            return False
        return True
    if isinstance(value, dict):
        return any(_capability_value_valid(item) for item in value.values())
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and not text.startswith("RSCP_ERR_")
    return True


# Delays in seconds before retrying a set power request the E3DC rejected with
# RSCP_ERR_ALREADY_IN_USE. pye3dc's immediate retries do not get past it.
_SET_POWER_ALREADY_IN_USE_RETRY_DELAYS: Final[tuple[float, ...]] = (0.5, 1.0, 2.0)

# Maps the system status flags as delivered by get_system_status() onto our
# coordinator data keys. All of them are booleans describing the current state of
# the E3/DC energy management unit.
_SYSTEM_STATUS_FLAGS: Final[dict[str, str]] = {
    "acModeBlocked": "system-ac-mode-blocked",
    "batteryModuleAlive": "system-battery-module-alive",
    "chargeIdlePeriodActive": "system-charge-idle-period-active",
    "dcdcAlive": "system-dcdc-alive",
    "dischargeIdlePeriodActive": "system-discharge-idle-period-active",
    "emergencyPowerOverride": "system-emergency-power-override",
    "emergencyPowerStarted": "system-emergency-power-started",
    "emergencyReserveReached": "system-emergency-reserve-reached",
    "emsAlive": "system-ems-alive",
    "powerMeterAlive": "system-power-meter-alive",
    "powerSaveEnabled": "system-power-save-active",
    "pvDerated": "system-pv-derated",
    "pvInverterInited": "system-pv-inverter-inited",
    "pvModuleAlive": "system-pv-module-alive",
    "rescueBatteryEnabled": "system-rescue-battery-enabled",
    "serverConnectionAlive": "system-server-connection-alive",
    "socSyncRequested": "system-soc-sync-requested",
    "sysConfChecked": "system-configuration-checked",
    "waitForWeatherBreakthrough": "system-wait-for-weather-breakthrough",
    "wallBoxAlive": "system-wallbox-alive",
}

# EMS_EMERGENCY_POWER_STATUS / Modbus register 40084
_EMERGENCY_POWER_STATUS_MAP: Final[dict[int, str]] = {
    0: "not_supported",
    1: "active",
    2: "not_active",
    3: "not_available",
    4: "motor_switch_wrong_position",
}


class E3DCWallbox(TypedDict):
    """E3DC Wallbox, keeps general information, attributes and identity data for an individual wallbox."""

    index: int
    key: str
    deviceInfo: DeviceInfo
    lowerCurrentLimit: int
    upperCurrentLimit: int


class E3DCCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """E3DC Coordinator, fetches all relevant data and provides proxies for all service calls."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize E3DC Coordinator and connect."""
        assert isinstance(config_entry.unique_id, str)
        self.uid: str = config_entry.unique_id
        self.proxy = E3DCProxy(hass, config_entry)
        self._mydata: dict[str, Any] = {}
        self._sw_version: str = ""
        self._update_guard_powersettings: bool = False
        self._update_guard_wallboxsettings: bool = False
        self._update_guard_emergency_power_reserve: bool = False
        self.config_entry: ConfigEntry = config_entry
        self._wallboxes: list[E3DCWallbox] = []
        self._sgready_available: bool = False
        self._timezone_offset: int = 0
        self._next_stat_update: float = 0
        self._next_eh_update: float = 0
        self._pvi_temperature_count: int = 0
        self._isFarmController: bool = config_entry.data.get("farmcontroller", False)
        self._hub_device_id: str | None = None
        self._capabilities: dict[str, bool | None] = {}
        self._pending_capability_probes: dict[str, Any] = {}
        self._capability_retry_counts: dict[str, int] = {}
        self._capability_retry_ready_at: float = 0
        self._capability_retry_attempts: int = 0
        self._network_info: dict[str, Any] | None = None
        self._supported_regulator_modes: Any = None
        self._next_slow_update: float = 0
        self._next_emergency_power_reserve_update: float = 0
        self._next_medium_update: float = 0
        self._warned_loaders: set[str] = set()
        self._battery_indices: list[int] = []
        self._dcdc_indices: list[int] = []
        self._pvi_indices: list[int] = []
        self._wallbox_capabilities: dict[int, dict[str, bool | None]] = {}
        self._pending_wallbox_probes: dict[tuple[int, str], tuple[Any, Any]] = {}

        # Initialize battery manager
        self.battery_manager = E3DCBatteryManager(
            hass=hass,
            uid=self.uid,
            proxy=self.proxy,
            mydata=self._mydata,
            config_entry_id=config_entry.entry_id,
            hub_device_id_callback=lambda: self.hub_device_id,
            create_battery_devices_callback=lambda: self.config_entry.options.get(
                CONF_CREATE_BATTERY_DEVICES, DEFAULT_CREATE_BATTERY_DEVICES
            ),
        )

        self._stop_set_power_mode = None
        self._set_power_lock = asyncio.Lock()
        hass.bus.async_listen_once(
            EventType("homeassistant_stop"), self._shutdown_power_mode
        )

        self._mydata["set-power-mode"] = SetPowerMode.NORMAL.value
        self._mydata["set-power-value"] = None

        scan_interval = int(
            config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        scan_interval = max(MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, scan_interval))

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )

    async def async_connect(self) -> None:
        """Establish connection to E3DC."""

        # TODO: Beautify this, make the code flow with the connects/disconnects more natural.
        # Have a call to autoconf, then connect with it.
        await self.hass.async_add_executor_job(self.proxy.connect)
        await self._async_connect_additional_powermeters()
        await self._async_identify_pvi_temperatures()

        self._mydata["system-derate-percent"] = self.proxy.e3dc.deratePercent
        self._mydata["system-derate-power"] = self.proxy.e3dc.deratePower
        self._mydata["system-additional-source-available"] = (
            self.proxy.e3dc.externalSourceAvailable != 0
        )
        self._mydata["system-battery-installed-capacity"] = (
            self.proxy.e3dc.installedBatteryCapacity
        )
        self._mydata["system-battery-installed-peak"] = (
            self.proxy.e3dc.installedPeakPower
        )
        self._mydata["system-ac-maxpower"] = self.proxy.e3dc.maxAcPower
        self._mydata["system-battery-charge-max"] = self.proxy.e3dc.maxBatChargePower
        self._mydata["system-battery-discharge-max"] = (
            self.proxy.e3dc.maxBatDischargePower
        )
        self._mydata["system-mac"] = self.proxy.e3dc.macAddress
        self._mydata["model"] = self.proxy.e3dc.model
        self._mydata["system-battery-discharge-minimum-default"] = (
            self.proxy.e3dc.startDischargeDefault
        )

        # Idea: Maybe Port this to e3dc lib, it can query this in one go during startup.
        self._sw_version = await self.hass.async_add_executor_job(
            self.proxy.get_software_version
        )

        # Register the hub device explicitly so its registry id is available
        # for via_device_id links on child devices (wallboxes, battery
        # packs/modules) created during identification below.
        self._hub_device_id = async_register_device(
            self.hass,
            self.config_entry.entry_id,
            self.device_info(),
        )

        await self._load_timezone_settings()
        await self._async_detect_capabilities()
        await self._load_static_system_info()

    def _log_loader_error(self, key: str, message: str, ex: Exception) -> None:
        """Log a polling failure once as warning, afterwards as debug."""
        if key not in self._warned_loaders:
            self._warned_loaders.add(key)
            _LOGGER.warning("%s: %s", message, ex)
        else:
            _LOGGER.debug("%s: %s", message, ex)

    async def _probe_capability(
        self,
        name: str,
        func: Any,
        validator: Any = _capability_value_valid,
    ) -> bool | None:
        """Run one single-attempt capability probe.

        Returns False only when the device explicitly reports the tag as
        unsupported. Transient/ambiguous errors return None and are retried a
        bounded number of times later.
        """
        try:
            result = await self.hass.async_add_executor_job(func)
        except E3DCFeatureUnsupportedError as ex:
            _LOGGER.debug("Capability '%s' not supported: %s", name, ex)
            return False
        except HomeAssistantError as ex:
            _LOGGER.debug("Capability probe '%s' failed transiently: %s", name, ex)
            return None
        except Exception as ex:  # noqa: BLE001 - never fail setup on a probe
            _LOGGER.debug("Capability probe '%s' failed: %s", name, ex)
            return None
        return validator(result)

    async def _discover_with_retries(
        self, name: str, func: Any, attempts: int = _MAX_CAPABILITY_RETRIES
    ) -> Any | None:
        """Run an index discovery call with bounded retries and a warning."""
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return await self.hass.async_add_executor_job(func)
            except E3DCFeatureUnsupportedError as ex:
                # The device does not implement this discovery request at all;
                # retrying or suggesting a reload would not help.
                _LOGGER.debug("%s discovery not supported: %s", name, ex)
                return None
            except Exception as ex:  # noqa: BLE001 - discovery must not fail setup
                last_error = ex
                _LOGGER.debug(
                    "%s discovery failed (attempt %s/%s): %s",
                    name,
                    attempt + 1,
                    attempts,
                    ex,
                )
        _LOGGER.warning(
            "%s discovery failed after %s attempts; falling back to index 0. "
            "Reload the integration if additional devices are present: %s",
            name,
            attempts,
            last_error,
        )
        return None

    async def _async_detect_capabilities(self) -> None:
        """Detect which optional RSCP features the device supports.

        Runs once at connect time. Each probe is one request; unsupported tags
        are cached as False, transient failures as None with bounded retries.
        """
        self._capabilities = {}
        self._pending_capability_probes = {}
        self._capability_retry_counts = {}
        self._capability_retry_attempts = 0
        self._network_info = None
        self._capability_retry_ready_at = time() + _CAPABILITY_RETRY_BASE_INTERVAL

        def _regulator_modes() -> Any:
            result = self.proxy.get_supported_regulator_modes()
            self._supported_regulator_modes = result
            return result

        def _network_info() -> Any:
            result = self.proxy.get_network_info(retries=0)
            self._network_info = result
            return result

        def _emergency_power_reserve() -> Any:
            # Keep the result, the number entity needs the maximum at setup.
            result = self.proxy.get_emergency_power_reserve(retries=0)
            self._process_emergency_power_reserve(result)
            return result

        def _saved_errors() -> Any:
            # Keep the result, so the sensor has a value right after setup.
            result = self.proxy.get_saved_errors(retries=0)
            self._process_saved_errors(result)
            return result

        probes: list[tuple[str, Any]] = [
            ("sys_fs_usage", partial(self.proxy.get_fs_usage, retries=0)),
            ("sys_network", _network_info),
            (
                "sys_server",
                partial(self.proxy.get_server_online_status, retries=0),
            ),
            ("sys_update", partial(self.proxy.get_update_status, retries=0)),
            ("emergency_power_reserve", _emergency_power_reserve),
            ("saved_errors", _saved_errors),
        ]

        probes.extend(
            [
                (
                    "ems_limits",
                    partial(self.proxy.get_used_charge_discharge_limits, retries=0),
                ),
                (
                    "peak_shaving",
                    partial(self.proxy.get_peak_shaving_power, retries=0),
                ),
                (
                    "ep_delay",
                    partial(self.proxy.get_ep_delay, retries=0),
                ),
                (
                    "max_fuse_power",
                    partial(self.proxy.get_max_fuse_power, retries=0),
                ),
                (
                    "connected_power",
                    partial(self.proxy.get_connected_power, retries=0),
                ),
                ("regulator", _regulator_modes),
                (
                    "battery_training",
                    partial(self.proxy.get_battery_training_mode, retries=0),
                ),
                (
                    "ep_wallbox",
                    partial(self.proxy.get_ep_wallbox_allow, retries=0),
                ),
                (
                    "error_buzzer",
                    partial(self.proxy.get_error_buzzer_enabled, retries=0),
                ),
            ]
        )
        if not self._isFarmController:
            probes.append(
                (
                    "pvi_device_silence",
                    partial(self.proxy.get_pvi_device_silence, retries=0),
                )
            )

        # Discover PV inverters (already identified during connect).
        pvi_indices: list[int] = []
        if not self._isFarmController:
            config = getattr(self.proxy, "e3dc_config", None)
            pvis = config.get("pvis") if isinstance(config, dict) else None
            if isinstance(pvis, list):
                pvi_indices = sorted(
                    {
                        int(entry["index"])
                        for entry in pvis
                        if isinstance(entry, dict) and "index" in entry
                    }
                )
            if not pvi_indices:
                pvi_indices = [0]
        self._pvi_indices = pvi_indices
        for idx in pvi_indices:
            probes.append(
                (
                    f"pvi_extended:{idx}",
                    partial(self.proxy.get_pvi_on_grid, idx, retries=0),
                )
            )

        # Discover battery packs and build per-index probes only when battery
        # devices are enabled; otherwise keep battery identification skipped.
        battery_indices: list[int] = []
        if self.create_battery_devices:
            battery_indices = [0]
            batteries = await self._discover_with_retries(
                "Battery pack index", self.proxy.get_batteries
            )
            if isinstance(batteries, list):
                discovered = sorted(
                    {
                        int(entry["index"])
                        for entry in batteries
                        if isinstance(entry, dict) and "index" in entry
                    }
                )
                if discovered:
                    battery_indices = discovered
        self._battery_indices = battery_indices
        for idx in battery_indices:
            probes.append(
                (
                    f"battery_cells:{idx}",
                    partial(
                        self.proxy.get_battery_cell_voltage_range,
                        idx,
                        retries=0,
                    ),
                )
            )

        # Discover DCDC controller count (fall back to index 0).
        dcdc_indices = [0]
        dcdc_count = await self._discover_with_retries(
            "DCDC controller count",
            partial(self.proxy.get_dcdc_count, retries=0),
        )
        if (
            isinstance(dcdc_count, int)
            and not isinstance(dcdc_count, bool)
            and dcdc_count > 0
        ):
            dcdc_indices = list(range(dcdc_count))
        self._dcdc_indices = dcdc_indices
        for idx in dcdc_indices:
            probes.append(
                (
                    f"dcdc:{idx}",
                    partial(self.proxy.get_dcdc_data, idx, retries=0),
                )
            )

        for name, func in probes:
            result = await self._probe_capability(name, func)
            self._capabilities[name] = result
            if result is None:
                self._pending_capability_probes[name] = func

        _LOGGER.debug("Detected capabilities: %s", self._capabilities)

    async def _async_retry_unknown_capabilities(self) -> None:
        """Retry transient probe failures a bounded number of times."""
        if (
            not self._pending_capability_probes and not self._pending_wallbox_probes
        ) or time() < self._capability_retry_ready_at:
            return

        for name, func in list(self._pending_capability_probes.items()):
            result = await self._probe_capability(name, func)
            if result is None:
                count = self._capability_retry_counts.get(name, 0) + 1
                self._capability_retry_counts[name] = count
                if count >= _MAX_CAPABILITY_RETRIES:
                    self._pending_capability_probes.pop(name, None)
                    _LOGGER.debug(
                        "Capability '%s' still unavailable after %s retries; "
                        "giving up until the integration is reloaded",
                        name,
                        count,
                    )
                else:
                    _LOGGER.debug(
                        "Capability '%s' still unavailable transiently, retrying later",
                        name,
                    )
                continue
            self._capabilities[name] = result
            self._pending_capability_probes.pop(name, None)
            if result is True:
                _LOGGER.info(
                    "Capability '%s' became available after startup; reload the "
                    "integration to create its entities",
                    name,
                )

        for (wallbox_index, name), (
            func,
            validator,
        ) in list(self._pending_wallbox_probes.items()):
            result = await self._probe_wallbox_capability(
                wallbox_index, name, func, validator
            )
            if result is None:
                retry_key = f"wallbox:{wallbox_index}:{name}"
                count = self._capability_retry_counts.get(retry_key, 0) + 1
                self._capability_retry_counts[retry_key] = count
                if count >= _MAX_CAPABILITY_RETRIES:
                    self._pending_wallbox_probes.pop((wallbox_index, name), None)
                    _LOGGER.debug(
                        "Wallbox %s capability '%s' still unavailable after %s "
                        "retries; giving up until the integration is reloaded",
                        wallbox_index,
                        name,
                        count,
                    )
                else:
                    _LOGGER.debug(
                        "Wallbox %s capability '%s' still unavailable "
                        "transiently, retrying later",
                        wallbox_index,
                        name,
                    )
                continue
            self._pending_wallbox_probes.pop((wallbox_index, name), None)
            if result is True:
                _LOGGER.info(
                    "Wallbox %s capability '%s' became available after startup; "
                    "reload the integration to create its entities",
                    wallbox_index,
                    name,
                )

        if self._pending_capability_probes or self._pending_wallbox_probes:
            self._capability_retry_attempts += 1
            delay = min(
                _CAPABILITY_RETRY_BASE_INTERVAL
                * (2 ** (self._capability_retry_attempts - 1)),
                _MAX_CAPABILITY_RETRY_INTERVAL,
            )
            self._capability_retry_ready_at = time() + delay

    async def _probe_wallbox_capability(
        self,
        wallbox_index: int,
        name: str,
        func: Any,
        validator: Any,
    ) -> bool | None:
        """Run one single-attempt per-wallbox capability probe."""
        try:
            data = await self.hass.async_add_executor_job(func)
        except E3DCFeatureUnsupportedError as ex:
            _LOGGER.debug(
                "Wallbox %s capability '%s' not supported: %s",
                wallbox_index,
                name,
                ex,
            )
            result: bool | None = False
        except HomeAssistantError as ex:
            _LOGGER.debug(
                "Wallbox %s capability '%s' failed transiently: %s",
                wallbox_index,
                name,
                ex,
            )
            result = None
        except Exception as ex:  # noqa: BLE001 - never fail setup on a probe
            _LOGGER.debug(
                "Wallbox %s capability probe '%s' failed: %s",
                wallbox_index,
                name,
                ex,
            )
            result = None
        else:
            result = validator(data)
        self._wallbox_capabilities.setdefault(wallbox_index, {})[name] = result
        return result

    async def async_detect_wallbox_capabilities(self) -> None:
        """Detect optional capabilities separately for every wallbox."""
        self._wallbox_capabilities = {}
        self._pending_wallbox_probes = {}
        if not self._wallboxes:
            return

        def _phases_valid(data: Any) -> bool:
            if not isinstance(data, dict):
                return False
            return any(
                isinstance(data.get(key), (int, float))
                and not isinstance(data.get(key), bool)
                and _capability_value_valid(data.get(key))
                for key in (
                    "power_l1",
                    "power_l2",
                    "power_l3",
                    "energy_l1",
                    "energy_l2",
                    "energy_l3",
                )
            )

        def _diag_valid(data: Any) -> bool:
            if not isinstance(data, dict):
                return False
            return any(
                _capability_value_valid(data.get(key))
                for key in (
                    "diag_errors",
                    "diag_warnings",
                    "diag_temp_1",
                    "diag_temp_2",
                )
            )

        def _rfid_valid(data: Any) -> bool:
            if not isinstance(data, dict):
                return False
            return any(
                isinstance(data.get(key), bool)
                for key in ("auth_required", "rfid_reader_enabled")
            )

        def _session_valid(data: Any) -> bool:
            # A valid response without a connected vehicle has no session
            # fields yet, so any successfully parsed dictionary is supported.
            return isinstance(data, dict)

        for wallbox in self._wallboxes:
            wallbox_index = wallbox["index"]
            probe_specs = (
                (
                    "wallbox_phases",
                    partial(
                        self.proxy.get_wallbox_phase_data,
                        wallbox_index,
                        retries=0,
                    ),
                    _phases_valid,
                ),
                (
                    "wallbox_diag",
                    partial(
                        self.proxy.get_wallbox_diagnostics,
                        wallbox_index,
                        retries=0,
                    ),
                    _diag_valid,
                ),
                (
                    "wallbox_auto_phase",
                    partial(
                        self.proxy.get_wallbox_auto_phase_switch,
                        wallbox_index,
                        retries=0,
                    ),
                    _capability_value_valid,
                ),
                (
                    "wallbox_rfid",
                    partial(
                        self.proxy.get_wallbox_auth_settings,
                        wallbox_index,
                        retries=0,
                    ),
                    _rfid_valid,
                ),
                (
                    "wallbox_session",
                    partial(
                        self.proxy.get_wallbox_session,
                        wallbox_index,
                        retries=0,
                    ),
                    _session_valid,
                ),
            )
            for name, func, validator in probe_specs:
                result = await self._probe_wallbox_capability(
                    wallbox_index, name, func, validator
                )
                if result is None:
                    self._pending_wallbox_probes[(wallbox_index, name)] = (
                        func,
                        validator,
                    )

        # Wallboxes are only known after the first refresh; ensure the next
        # medium poll reads their optional data right away.
        self._next_medium_update = 0
        _LOGGER.debug(
            "Detected per-wallbox capabilities: %s", self._wallbox_capabilities
        )

    def has_wallbox_capability(self, wallbox_index: int, name: str) -> bool:
        """Return True if the given wallbox supports an optional feature."""
        return self._wallbox_capabilities.get(wallbox_index, {}).get(name) is True

    def has_capability(self, name: str) -> bool:
        """Return True if the device supports the given optional feature."""
        return self._capabilities.get(name) is True

    @property
    def capabilities(self) -> dict[str, bool | None]:
        """Return the detected capability flags."""
        return self._capabilities

    def _enabled_entity_unique_ids(self) -> set[str]:
        """Return unique IDs of enabled entities for this config entry."""
        ent_reg = er.async_get(self.hass)
        return {
            entry.unique_id
            for entry in er.async_entries_for_config_entry(
                ent_reg, self.config_entry.entry_id
            )
            if entry.platform == DOMAIN and entry.disabled_by is None
        }

    def _has_enabled_hub_entities(self, keys: Any) -> bool:
        """Return True if any hub entity key has an enabled registry entry."""
        enabled = self._enabled_entity_unique_ids()
        return any(f"{self.uid}_{key}" in enabled for key in keys)

    def _has_enabled_unique_ids(self, unique_ids: Any) -> bool:
        """Return True if any of the given unique IDs is enabled."""
        enabled = self._enabled_entity_unique_ids()
        return any(unique_id in enabled for unique_id in unique_ids)

    @property
    def regulator_mode_options(self) -> list[str]:
        """Return the regulator modes supported by the device."""
        mask = self._supported_regulator_modes
        if isinstance(mask, int) and not isinstance(mask, bool) and mask > 0:
            options = [str(i) for i in range(8) if mask & (1 << i)]
            if options:
                return options
        return ["0", "1", "2"]

    @property
    def pvi_indices(self) -> list[int]:
        """Return discovered PV inverter indices."""
        return list(self._pvi_indices)

    @property
    def battery_indices(self) -> list[int]:
        """Return discovered battery pack indices."""
        return list(self._battery_indices)

    @property
    def dcdc_indices(self) -> list[int]:
        """Return discovered DCDC converter indices."""
        return list(self._dcdc_indices)

    async def _load_static_system_info(self) -> None:
        """Load static network information once at connect time."""
        if not self.has_capability("sys_network"):
            return
        network_data = self._network_info
        if network_data is None:
            try:
                network_data = await self.hass.async_add_executor_job(
                    self.proxy.get_network_info
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "sys_network", "Failed to load static network info", ex
                )
                return
        self._mydata["sys-ip-address"] = network_data.get("ip_address")

    async def async_identify_farm(self, hass: HomeAssistant) -> None:
        """Identify if device is part of a farm and initiate farm controller configuration if so."""

        await initialize_farm_controller_flow_if_needed(
            hass,
            self.proxy,
            self.config_entry.data.get(CONF_USERNAME, None),
            self.config_entry.data.get(CONF_PASSWORD, None),
            self.config_entry.data.get(CONF_RSCPKEY, None),
        )

    async def async_identify_wallboxes(self, hass: HomeAssistant) -> None:
        """Identify availability of Wallboxes if get_wallbox_identification_data() returns meaningful data."""
        if self._isFarmController:
            """Farm Controller does not support wallboxes. They are handled by child."""
            return

        for wallbox_index in range(0, MAX_WALLBOXES_POSSIBLE - 1):
            try:
                request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                    self.proxy.get_wallbox_identification_data, wallbox_index
                )
            except HomeAssistantError as ex:
                _LOGGER.warning(
                    "Failed to load wallbox with index %s, not updating data: %s",
                    wallbox_index,
                    ex,
                )
                return

            if "macAddress" in request_data:
                _LOGGER.debug("Wallbox with index %s has been found", wallbox_index)

                unique_id = dr.format_mac(request_data["macAddress"])
                wallboxType = request_data["wallboxType"]
                model = f"Wallbox Type {wallboxType}"

                raw_device_info: dict[str, Any] = {
                    "identifiers": {(DOMAIN, unique_id)},
                    "manufacturer": "E3DC",
                    "name": request_data["deviceName"],
                    "model": model,
                    "sw_version": request_data["firmwareVersion"],
                    "serial_number": request_data["wallboxSerial"],
                    "connections": {
                        (
                            dr.CONNECTION_NETWORK_MAC,
                            dr.format_mac(request_data["macAddress"]),
                        )
                    },
                    "configuration_url": "https://my.e3dc.com/",
                }
                assert isinstance(self.hub_device_id, str)
                raw_device_info["via_device_id"] = self.hub_device_id
                deviceInfo = cast(DeviceInfo, raw_device_info)

                wallbox: E3DCWallbox = {
                    "index": wallbox_index,
                    "key": unique_id,
                    "deviceInfo": deviceInfo,
                    "lowerCurrentLimit": request_data["lowerCurrentLimit"],
                    "upperCurrentLimit": request_data["upperCurrentLimit"],
                }
                self.wallboxes.append(wallbox)
            else:
                _LOGGER.debug("No Wallbox with index %s has been found", wallbox_index)

    async def async_identify_sgready(self) -> None:
        """Identify availability of SG Ready support."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_sgready_state
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to identify SG Ready capability, assuming disabled: %s", ex
            )
            self._sgready_available = False
            return

        self._sgready_available = bool(request_data.get("sgready-active"))
        if self._sgready_available:
            _LOGGER.debug("SG Ready support detected")
        else:
            _LOGGER.debug("SG Ready support not active")

    @property
    def hub_device_id(self) -> str | None:
        """Return the device registry id of the main E3DC hub device."""
        return self._hub_device_id

    # Getter for _wallboxes
    @property
    def wallboxes(self) -> list[E3DCWallbox]:
        """Get the list of wallboxes."""
        return self._wallboxes

    @property
    def sgready_available(self) -> bool:
        """Return if SG Ready information is available."""
        return self._sgready_available

    @property
    def pvi_temperature_count(self) -> int:
        """Return the number of PVI temperature sensors on the first inverter."""
        return self._pvi_temperature_count

    @property
    def create_battery_devices(self) -> bool:
        """Flag indicating if battery devices should be created."""
        return self.battery_manager.create_battery_devices

    @property
    def batteries(self) -> list[E3DCBattery]:
        """Get the list of identified battery modules."""
        return self.battery_manager.batteries

    @property
    def battery_packs(self) -> list[E3DCBatteryPack]:
        """Get the list of battery packs for the configured batteries."""
        return self.battery_manager.battery_packs

    @property
    def additional_production_available(self) -> bool:
        """Return True if an additional production source is present.

        Used to enable the aggregated ``additional-production`` sensor by
        default when an external inverter / additional source exists. Checks
        both the E3DC ``externalSourceAvailable`` flag and concrete powermeter
        types discovered at connect time.
        """
        if self._mydata.get("system-additional-source-available"):
            return True

        for powermeter in self.proxy.e3dc_config.get("powermeters", []):
            if powermeter["type"] in (
                PowermeterType.PM_TYPE_ADDITIONAL_PRODUCTION.value,
                PowermeterType.PM_TYPE_ADDITIONAL.value,
            ):
                return True
        return False

    async def async_identify_batteries(self, hass: HomeAssistant) -> None:
        """Identify installed battery modules if enabled via options (delegates to battery manager)."""
        await self.battery_manager.async_identify_batteries()

    # Setter for individual wallbox values
    def setWallboxValue(self, index: int, key: str, value: Any) -> None:
        """Set the value for a specific key in a wallbox identified by its index."""
        for wallbox in self._wallboxes:
            if wallbox["index"] == index:
                wallbox[key] = value
                _LOGGER.debug(f"Set {key} to {value} for wallbox with index {index}")
                return
        raise ValueError(f"Wallbox with index {index} not found")

    # Getter for individual wallbox values
    def getWallboxValue(self, index: int, key: str) -> Any:
        """Get the value for a specific key in a wallbox identified by its index."""
        for wallbox in self._wallboxes:
            if wallbox["index"] == index:
                value = wallbox.get(key)
                if value is not None:
                    _LOGGER.debug(
                        f"Got {key} value {value} for wallbox with index {index}"
                    )
                    return value
                else:
                    raise KeyError(f"Key {key} not found in wallbox with index {index}")
        raise ValueError(f"Wallbox with index {index} not found")

    async def _async_identify_pvis(self) -> list[dict[str, Any]]:
        """Identify installed PVIs, empty if unsupported (e.g. Farm Controller, #424)."""
        if self._isFarmController:
            return []
        try:
            return await self.hass.async_add_executor_job(self.proxy.get_pvis)
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to identify PVIs, skipping PVI sensors: %s", ex)
            return []

    async def _async_identify_pvi_temperatures(self) -> None:
        """Identify the PVI temperature sensor count, zero if unsupported."""
        self._pvi_temperature_count = 0
        if self._isFarmController:
            return
        try:
            self._pvi_temperature_count = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_temperature_count
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to identify PVI temperature sensors, skipping them: %s", ex
            )

    async def _async_connect_additional_powermeters(self) -> None:
        """Identify the installed powermeters and reconnect to E3DC with this config."""
        # TODO: Restructure config so that we are indexed by powemeter ID.
        self.proxy.e3dc_config["powermeters"] = await self.hass.async_add_executor_job(
            self.proxy.get_powermeters
        )
        # Keep discovered PVIs (incl. corrected max string count, see #413)
        # across reconnect, otherwise pye3dc falls back to [{"index": 0}]
        # without a "strings" key.
        self.proxy.e3dc_config["pvis"] = await self._async_identify_pvis()

        for powermeter in self.proxy.e3dc_config["powermeters"]:
            if powermeter["type"] == PowermeterType.PM_TYPE_ROOT.value:
                powermeter["name"] = "Root PM"
                powermeter["key"] = "root-pm"
                powermeter["total-state-class"] = SensorStateClass.TOTAL
                powermeter["negate-measure"] = False

            else:
                powermeter["name"] = (
                    powermeter["typeName"]
                    .replace("PM_TYPE_", "")
                    .replace("_", " ")
                    .capitalize()
                )
                powermeter["key"] = (
                    powermeter["typeName"]
                    .replace("PM_TYPE_", "")
                    .replace("_", "-")
                    .lower()
                    + "-"
                    + str(powermeter["index"])
                )

                match powermeter["type"]:
                    case (
                        PowermeterType.PM_TYPE_ADDITIONAL_PRODUCTION.value
                        | PowermeterType.PM_TYPE_ADDITIONAL.value
                    ):
                        powermeter["total-state-class"] = (
                            SensorStateClass.TOTAL_INCREASING
                        )
                        powermeter["negate-measure"] = True

                    case PowermeterType.PM_TYPE_ADDITIONAL_CONSUMPTION.value:
                        powermeter["total-state-class"] = (
                            SensorStateClass.TOTAL_INCREASING
                        )
                        powermeter["negate-measure"] = False

                    case _:
                        powermeter["total-state-class"] = SensorStateClass.TOTAL
                        powermeter["negate-measure"] = False

        await self.hass.async_add_executor_job(self.proxy.disconnect)
        await self.hass.async_add_executor_job(
            self.proxy.connect,
            self.proxy.e3dc_config,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Update all data required by our entities in one go."""

        # Now we've to update all dynamic values in self._mydata,
        # connect did already retrieve all static values.

        _LOGGER.debug("Polling general status information")
        await self._load_and_process_poll()

        _LOGGER.debug("Polling system status information")
        await self._load_and_process_system_status()

        _LOGGER.debug("Polling emergency power status")
        await self._load_and_process_emergency_power_status()

        if (
            self.has_capability("emergency_power_reserve")
            and time() >= self._next_emergency_power_reserve_update
        ):
            if self._update_guard_emergency_power_reserve is False:
                _LOGGER.debug("Polling emergency power reserve")
                await self._load_and_process_emergency_power_reserve()
                self._next_emergency_power_reserve_update = (
                    time() + _EMERGENCY_POWER_RESERVE_REFRESH_INTERVAL
                )
            else:
                _LOGGER.debug(
                    "Not polling emergency power reserve, it is updating right now"
                )

        # TODO: Check if we need to replace this with a safe IPC sync
        if self._update_guard_powersettings is False:
            _LOGGER.debug("Poll power settings")
            await self._load_and_process_power_settings()
        else:
            _LOGGER.debug("Not polling powersettings, they are updating right now")

        _LOGGER.debug("Polling manual charge information")
        await self._load_and_process_manual_charge()

        _LOGGER.debug("Getting SG Ready status information")
        await self._load_and_process_sgready_state()

        _LOGGER.debug("Polling additional powermeters")
        await self._load_and_process_powermeters_data()

        _LOGGER.debug("Polling PVI string data")
        await self._load_and_process_pvi_strings_data()

        if self._update_guard_wallboxsettings is False:
            if self.wallboxes:
                _LOGGER.debug("Polling wallbox")
                await self._load_and_process_wallbox_data(
                    include_optional=time() >= self._next_medium_update
                )
            else:
                _LOGGER.debug("Skipping wallbox poll, no wallboxes configured")
        else:
            _LOGGER.debug("Not polling wallbox, they are updating right now")

        if self.create_battery_devices:
            _LOGGER.debug("Polling battery data")
            await self.battery_manager.async_load_and_process_battery_data()

        await self._async_retry_unknown_capabilities()

        slow_due = time() >= self._next_slow_update
        medium_due = slow_due or time() >= self._next_medium_update

        if medium_due:
            _LOGGER.debug("Polling DCDC converter data")
            await self._load_and_process_dcdc_data()

            _LOGGER.debug("Polling battery extended data")
            await self._load_and_process_battery_extended(include_cells=True)

            _LOGGER.debug("Polling PVI extended data")
            await self._load_and_process_pvi_extended(
                include_power=True, include_energy=slow_due
            )

        if slow_due:
            _LOGGER.debug("Polling EMS limits data")
            await self._load_and_process_ems_limits()

            _LOGGER.debug("Polling EMS extended settings")
            await self._load_and_process_ems_extended()
            await self._load_and_process_wallbox_settings()

            _LOGGER.debug("Polling system info extended data")
            await self._load_and_process_system_info_extended(
                include_server=True, include_slow=True
            )
            self._next_slow_update = time() + _SLOW_REFRESH_INTERVAL
        if medium_due:
            self._next_medium_update = time() + _MEDIUM_REFRESH_INTERVAL

        # Only poll power statistics once per minute. E3DC updates it only once per 15
        # minutes anyway, this should be a good compromise to get the metrics shortly
        # before the end of the day.
        if self._next_stat_update < time():
            _LOGGER.debug("Polling DB power metrics (day/month/year)")
            await self._load_and_process_db_data_today()
            await self._load_and_process_db_data_period("month", "db-month")
            await self._load_and_process_db_data_period("year", "db-year")
            self._next_stat_update = time() + _STAT_REFRESH_INTERVAL
            # TODO: Reduce interval further, but take start_ts into account to get an
            # end of day reading of the metric.
        else:
            _LOGGER.debug("Skipping power metrics poll.")

        # Saved error history changes rarely; poll at most every five minutes.
        # DIAG current issues are intentionally not polled: E3DC returns
        # RSCP_ERR_ACCESS_DENIED for DIAG_REQ_CURRENT_ISSUES at normal user level.
        if (
            self.has_capability("saved_errors")
            and time() >= self._next_eh_update
            and self._has_enabled_hub_entities(("system-saved-errors",))
        ):
            _LOGGER.debug("Polling saved error history")
            await self._load_and_process_saved_errors()
            self._next_eh_update = time() + _EH_REFRESH_INTERVAL

        return self._mydata

    async def _load_and_process_power_settings(self) -> None:
        """Load and process power settings."""
        try:
            power_settings: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_power_settings
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load power settings, not updating data: %s", ex)
            return

        self._mydata["pset-limit-charge"] = power_settings["maxChargePower"]
        self._mydata["pset-limit-discharge"] = power_settings["maxDischargePower"]
        self._mydata["pset-limit-discharge-minimum"] = power_settings[
            "dischargeStartPower"
        ]
        self._mydata["pset-limit-enabled"] = power_settings["powerLimitsUsed"]
        self._mydata["pset-powersaving-enabled"] = power_settings["powerSaveEnabled"]
        self._mydata["pset-weatherregulationenabled"] = power_settings[
            "weatherRegulatedChargeEnabled"
        ]

    async def _load_and_process_system_status(self) -> None:
        """Load and process E3DC system status flags."""
        try:
            system_status: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_system_status
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load system status, not updating data: %s", ex)
            return

        for flag, key in _SYSTEM_STATUS_FLAGS.items():
            if flag not in system_status:
                _LOGGER.debug(
                    "System status did not include %s, keeping previous state", flag
                )
                continue

            self._mydata[key] = bool(system_status[flag])

    async def _load_and_process_emergency_power_reserve(self) -> None:
        """Load and process the emergency power reserve."""
        try:
            reserve: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_emergency_power_reserve
            )
        except HomeAssistantError as ex:
            self._log_loader_error(
                "emergency_power_reserve", "Failed to load emergency power reserve", ex
            )
            return

        self._process_emergency_power_reserve(reserve)

    def _process_emergency_power_reserve(self, reserve: dict[str, Any]) -> None:
        """Store the emergency power reserve values."""
        self._mydata["emergency-power-reserve"] = reserve["energy"]
        # The answer to a write carries no maximum, keep the last known one.
        if reserve["max-energy"] is not None:
            self._mydata["emergency-power-reserve-max"] = reserve["max-energy"]

    async def _load_and_process_poll(self) -> None:
        """Load and process standard poll data."""
        try:
            poll_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.poll
            )
            power_mode_job = self.hass.async_add_executor_job(self.proxy.get_power_mode)
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to poll, not updating data: %s", ex)
            return

        self._mydata["additional-production"] = poll_data["production"]["add"]
        self._mydata["autarky"] = poll_data["autarky"]
        self._mydata["battery-charge"] = max(0, poll_data["consumption"]["battery"])
        self._mydata["battery-discharge"] = (
            min(0, poll_data["consumption"]["battery"]) * -1
        )
        self._mydata["battery-netchange"] = poll_data["consumption"]["battery"]
        self._mydata["grid-consumption"] = max(0, poll_data["production"]["grid"])
        self._mydata["grid-netchange"] = poll_data["production"]["grid"]
        self._mydata["grid-production"] = min(0, poll_data["production"]["grid"]) * -1
        self._mydata["house-consumption"] = poll_data["consumption"]["house"]
        self._mydata["selfconsumption"] = poll_data["selfConsumption"]
        self._mydata["soc"] = poll_data["stateOfCharge"]
        self._mydata["solar-production"] = poll_data["production"]["solar"]
        self._mydata["wallbox-consumption"] = poll_data["consumption"]["wallbox"]

        power_mode: str = str(await power_mode_job)
        if PowerMode.has_value(power_mode):
            self._mydata["power-mode"] = power_mode
        else:
            _LOGGER.debug("Unknown power mode %s", power_mode)
            self._mydata["power-mode"] = f"Power mode {power_mode}"

    def _apply_db_data(self, prefix: str, db_data: dict[str, Any]) -> None:
        """Map E3DC DB statistics into coordinator data under the given prefix."""
        # The E3DC may report NaN (e.g. when production just started). Home
        # Assistant rejects non-finite numeric states, so map those to None.
        for key, source in (
            ("autarky", "autarky"),
            ("battery-charge", "bat_power_in"),
            ("battery-discharge", "bat_power_out"),
            ("grid-consumption", "grid_power_out"),
            ("grid-production", "grid_power_in"),
            ("house-consumption", "consumption"),
            ("selfconsumption", "consumed_production"),
            ("solar-production", "solarProduction"),
        ):
            self._mydata[f"{prefix}-{key}"] = finite_float_or_none(db_data[source])

        # Powermeter production can be signed depending on meter orientation.
        pm0 = abs(finite_float_or_none(db_data.get("pm0Production")) or 0)
        pm1 = abs(finite_float_or_none(db_data.get("pm1Production")) or 0)
        self._mydata[f"{prefix}-pm0-production"] = pm0
        self._mydata[f"{prefix}-pm1-production"] = pm1
        self._mydata[f"{prefix}-additional-production"] = pm0 + pm1

    async def _load_and_process_db_data_today(self) -> None:
        """Load and process retrieved db data settings."""
        try:
            db_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_db_data, self._get_db_data_day_timestamp(), 86400
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load daily stats, not updating data: %s", ex)
            return

        self._apply_db_data("db-day", db_data)
        self._mydata["db-day-startts"] = db_data["startTimestamp"]

    async def _load_and_process_db_data_period(self, period: str, prefix: str) -> None:
        """Load and process DB statistics for the current month or year."""
        start_ts, span = self._get_db_data_period_window(period)
        try:
            db_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_db_data, start_ts, span
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to load %s stats, not updating data: %s", period, ex
            )
            return

        if not db_data:
            _LOGGER.debug("Empty %s DB stats response, keeping previous data", period)
            return

        self._apply_db_data(prefix, db_data)
        self._mydata[f"{prefix}-startts"] = db_data["startTimestamp"]

    async def _load_and_process_manual_charge(self) -> None:
        """Loand and process manual charge status."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_manual_charge
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to load manual charge state, not updating data: %s", ex
            )
            return

        self._mydata["manual-charge-active"] = request_data["active"]
        self._mydata["manual-charge-energy"] = request_data["energy"]

    async def _load_and_process_saved_errors(self) -> None:
        """Load and process saved error history."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_saved_errors
            )
        except HomeAssistantError as ex:
            self._log_loader_error(
                "saved_errors", "Failed to load saved error history", ex
            )
            return

        self._process_saved_errors(request_data)

    def _process_saved_errors(self, saved_errors: dict[str, Any]) -> None:
        """Store the saved error history."""
        self._mydata["system-saved-errors"] = saved_errors["count"]
        self._mydata["system-saved-errors-list"] = saved_errors["errors"]

    async def _load_and_process_powermeters_data(self) -> None:
        """Load and process additional sources to existing data."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_powermeters_data
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load powermeters, not updating data: %s", ex)
            return

        for key, value in request_data.items():
            self._mydata[key] = value

    async def _load_and_process_pvi_strings_data(self) -> None:
        """Load and process per-string PV DC metrics."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_strings_data
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load PVI string data, not updating data: %s", ex)
            return

        for key, value in request_data.items():
            self._mydata[key] = value

    async def _load_and_process_ems_limits(self) -> None:
        """Load used charge/discharge limits."""
        if not self.has_capability("ems_limits") or not (
            self._has_enabled_hub_entities(
                ("ems-used-charge-limit", "ems-used-discharge-limit")
            )
        ):
            return
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_used_charge_discharge_limits
            )
        except HomeAssistantError as ex:
            self._log_loader_error("ems_limits", "Failed to load EMS limits", ex)
            return
        for key, value in data.items():
            self._mydata[f"ems-{key}"] = value

    async def _load_and_process_ems_extended(self) -> None:
        """Load slowly changing read-only EMS settings."""
        readers: tuple[tuple[str, str, Any], ...] = (
            (
                "peak_shaving",
                "ems-peak-shaving-power",
                self.proxy.get_peak_shaving_power,
            ),
            ("ep_delay", "ems-ep-delay", self.proxy.get_ep_delay),
            ("max_fuse_power", "ems-max-fuse-power", self.proxy.get_max_fuse_power),
            (
                "connected_power",
                "ems-connected-power",
                self.proxy.get_connected_power,
            ),
        )
        for capability, key, getter in readers:
            if not self.has_capability(capability) or not (
                self._has_enabled_hub_entities((key,))
            ):
                continue
            try:
                value = await self.hass.async_add_executor_job(getter)
            except HomeAssistantError as ex:
                self._log_loader_error(key, f"Failed to load {key}", ex)
                continue
            self._mydata[key] = value

        if self.has_capability("regulator"):
            for key, getter in (
                ("ems-regulator-mode", self.proxy.get_regulator_mode),
                ("ems-regulator-strategy", self.proxy.get_regulator_strategy),
            ):
                try:
                    value = await self.hass.async_add_executor_job(getter)
                except HomeAssistantError as ex:
                    self._log_loader_error(key, f"Failed to load {key}", ex)
                    continue
                if value is not None:
                    self._mydata[key] = str(value)

        boolean_readers: tuple[tuple[str, str, Any], ...] = (
            (
                "ep_wallbox",
                "ems-ep-wallbox-allow",
                self.proxy.get_ep_wallbox_allow,
            ),
            ("error_buzzer", "ems-error-buzzer", self.proxy.get_error_buzzer_enabled),
            (
                "battery_training",
                "bat-training-mode",
                self.proxy.get_battery_training_mode,
            ),
            (
                "pvi_device_silence",
                "pvi-device-silence",
                self.proxy.get_pvi_device_silence,
            ),
        )
        for capability, key, getter in boolean_readers:
            if not self.has_capability(capability):
                continue
            try:
                value = await self.hass.async_add_executor_job(getter)
            except HomeAssistantError as ex:
                self._log_loader_error(key, f"Failed to load {key}", ex)
                continue
            if value is not None:
                self._mydata[key] = bool(value)

    async def _load_and_process_wallbox_settings(self) -> None:
        """Load slowly changing per-wallbox settings."""
        for wallbox in self._wallboxes:
            wallbox_key = wallbox["key"]
            if self.has_wallbox_capability(wallbox["index"], "wallbox_auto_phase"):
                try:
                    value = await self.hass.async_add_executor_job(
                        self.proxy.get_wallbox_auto_phase_switch, wallbox["index"]
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"wallbox_auto_phase_{wallbox['index']}",
                        f"Failed to load wallbox {wallbox['index']} auto phase switch",
                        ex,
                    )
                else:
                    if value is not None:
                        self._mydata[f"{wallbox_key}-auto-phase-switch"] = bool(value)

            if self.has_wallbox_capability(wallbox["index"], "wallbox_rfid"):
                try:
                    settings = await self.hass.async_add_executor_job(
                        self.proxy.get_wallbox_auth_settings, wallbox["index"]
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"wallbox_rfid_{wallbox['index']}",
                        f"Failed to load wallbox {wallbox['index']} authorization settings",
                        ex,
                    )
                else:
                    if isinstance(settings, dict):
                        auth_required = settings.get("auth_required")
                        if isinstance(auth_required, bool):
                            self._mydata[f"{wallbox_key}-charge-authorization"] = (
                                auth_required
                            )
                        reader_enabled = settings.get("rfid_reader_enabled")
                        if isinstance(reader_enabled, bool):
                            self._mydata[f"{wallbox_key}-rfid-reader"] = reader_enabled

    async def _load_and_process_pvi_extended(
        self, include_power: bool = True, include_energy: bool = False
    ) -> None:
        """Load PVI on-grid status and apparent power."""
        if self._isFarmController:
            return
        for idx in self._pvi_indices:
            if not self.has_capability(f"pvi_extended:{idx}"):
                continue
            if include_power:
                if self._has_enabled_hub_entities((f"pvi-{idx}-on-grid",)):
                    try:
                        on_grid_data = await self.hass.async_add_executor_job(
                            self.proxy.get_pvi_on_grid, idx
                        )
                    except HomeAssistantError as ex:
                        self._log_loader_error(
                            f"pvi_on_grid:{idx}",
                            f"Failed to load PVI {idx} on-grid data",
                            ex,
                        )
                        on_grid_data = None
                    if on_grid_data is not None:
                        self._mydata[f"pvi-{idx}-on-grid"] = on_grid_data.get("on_grid")

                power_keys = tuple(
                    f"pvi-{idx}-apparent-l{phase}" for phase in (1, 2, 3)
                )
                if self._has_enabled_hub_entities(power_keys):
                    try:
                        power_data = await self.hass.async_add_executor_job(
                            self.proxy.get_pvi_apparent_power, idx
                        )
                    except HomeAssistantError as ex:
                        self._log_loader_error(
                            f"pvi_power:{idx}",
                            f"Failed to load PVI {idx} apparent power",
                            ex,
                        )
                    else:
                        for key, value in power_data.items():
                            self._mydata[f"pvi-{idx}-{key}"] = value

            if not include_energy:
                continue
            energy_keys = tuple(f"pvi-{idx}-ac-energy-l{phase}" for phase in (1, 2, 3))
            if not self._has_enabled_hub_entities(energy_keys):
                continue
            try:
                energy_data = await self.hass.async_add_executor_job(
                    self.proxy.get_pvi_ac_energy_all, idx
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    f"pvi_energy:{idx}",
                    f"Failed to load PVI {idx} AC energy",
                    ex,
                )
                continue
            for key, value in energy_data.items():
                self._mydata[f"pvi-{idx}-ac-{key}"] = value

    async def _load_and_process_dcdc_data(self) -> None:
        """Load and process DC-DC converter status data for all indices."""
        for idx in self._dcdc_indices:
            if not self.has_capability(f"dcdc:{idx}"):
                continue
            keys = tuple(
                f"dcdc-{idx}-{suffix}"
                for suffix in (
                    "u-bat",
                    "u-dcl",
                    "i-bat",
                    "i-dcl",
                    "p-bat",
                    "p-dcl",
                )
            )
            if not self._has_enabled_hub_entities(keys):
                continue
            try:
                request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                    self.proxy.get_dcdc_data, idx
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    f"dcdc:{idx}", f"Failed to load DCDC {idx} data", ex
                )
                continue
            prefix = f"dcdc-{idx}"
            for key in (
                "u_bat",
                "u_dcl",
                "i_bat",
                "i_dcl",
                "p_bat",
                "p_dcl",
            ):
                self._mydata[f"{prefix}-{key.replace('_', '-')}"] = request_data.get(
                    key
                )

    async def _load_and_process_battery_extended(
        self, include_cells: bool = True
    ) -> None:
        """Load battery cell voltages for all pack indices."""
        if not self.create_battery_devices:
            return
        for idx in self._battery_indices:
            if (
                include_cells
                and self.has_capability(f"battery_cells:{idx}")
                and self._has_enabled_hub_entities(
                    (f"bat-{idx}-max-cell-voltage", f"bat-{idx}-min-cell-voltage")
                )
            ):
                try:
                    cell_data = await self.hass.async_add_executor_job(
                        self.proxy.get_battery_cell_voltage_range, idx
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"battery_cells:{idx}",
                        f"Failed to load battery {idx} cell voltages",
                        ex,
                    )
                else:
                    self._mydata[f"bat-{idx}-max-cell-voltage"] = cell_data.get(
                        "max_cell_voltage"
                    )
                    self._mydata[f"bat-{idx}-min-cell-voltage"] = cell_data.get(
                        "min_cell_voltage"
                    )

    async def _load_and_process_system_info_extended(
        self, include_server: bool = True, include_slow: bool = False
    ) -> None:
        """Load server status, and filesystem/update info on slow refresh."""
        if (
            include_server
            and self.has_capability("sys_server")
            and self._has_enabled_hub_entities(
                ("sys-server-online", "sys-system-rebooting")
            )
        ):
            try:
                server_data = await self.hass.async_add_executor_job(
                    self.proxy.get_server_online_status
                )
            except HomeAssistantError as ex:
                self._log_loader_error("sys_server", "Failed to load server status", ex)
            else:
                self._mydata["sys-server-online"] = server_data.get("server_online")
                self._mydata["sys-system-rebooting"] = server_data.get(
                    "system_rebooting"
                )

        if not include_slow:
            return
        if self.has_capability("sys_fs_usage") and self._has_enabled_hub_entities(
            ("sys-fs-use-percent", "sys-fs-size")
        ):
            try:
                fs_data = await self.hass.async_add_executor_job(
                    self.proxy.get_fs_usage
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "sys_fs_usage", "Failed to load filesystem usage", ex
                )
            else:
                self._mydata["sys-fs-size"] = fs_data.get("fs_size")
                self._mydata["sys-fs-use-percent"] = _parse_fs_usage_percent(
                    fs_data.get("fs_use_percent")
                )
        if self.has_capability("sys_update") and self._has_enabled_hub_entities(
            ("sys-update-status",)
        ):
            try:
                update_status = await self.hass.async_add_executor_job(
                    self.proxy.get_update_status
                )
            except HomeAssistantError as ex:
                self._log_loader_error("sys_update", "Failed to load update status", ex)
            else:
                self._mydata["sys-update-status"] = _map_update_status(update_status)

    async def _load_and_process_emergency_power_status(self) -> None:
        """Load and process detailed EMS emergency power status."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_emergency_power_status
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to load emergency power status, not updating data: %s", ex
            )
            return

        raw_status = request_data["emergency-power-status"]
        try:
            status_code = int(raw_status)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Unknown emergency power status %s, keeping previous state", raw_status
            )
            return

        mapped_status = _EMERGENCY_POWER_STATUS_MAP.get(status_code)
        if mapped_status is None:
            # ENUM sensor rejects unknown options; keep previous mapped state.
            _LOGGER.warning(
                "Unknown emergency power status %s, keeping previous state",
                status_code,
            )
        else:
            self._mydata["emergency-power-status"] = mapped_status
        self._mydata["emergency-power-numeric-status"] = status_code

    async def _load_and_process_sgready_state(self) -> None:
        """Loand and process SG Ready state."""
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_sgready_state
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load SG Ready state, not updating data: %s", ex)
            return

        sgready_state_map = {
            1: "locked",
            2: "normal",
            3: "released",
            4: "start_up",
        }
        raw_state = request_data["sgready-state"]
        mapped_state = sgready_state_map.get(raw_state)
        if mapped_state is None:
            # The sensor is an ENUM sensor, values outside of its options list
            # would be rejected by HA, so keep the previous state instead.
            _LOGGER.warning(
                "Unknown SG Ready state %s, keeping previous state", raw_state
            )
        else:
            self._mydata["sgready-state"] = mapped_state
        self._mydata["sgready-numeric-state"] = request_data["sgready-numeric-state"]
        self._mydata["sgready-active"] = bool(request_data["sgready-active"])
        self._sgready_available = bool(request_data["sgready-active"])

    async def _load_and_process_wallbox_ems_settings(self) -> None:
        """Load and process EMS-level wallbox settings.

        These are independent of the per-wallbox readings, so a failure here
        (e.g. firmware without support for these RSCP tags) must not prevent
        the regular wallbox polling.
        """
        try:
            ems_wb_state: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_wallbox_ems_settings
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to load EMS wallbox settings, not updating them: %s", ex
            )
            return

        self._mydata["battery-before-car-mode"] = ems_wb_state[
            "battery-before-car-mode"
        ]
        self._mydata["battery-to-car-mode"] = ems_wb_state["battery-to-car-mode"]
        self._mydata["battery-wallbox-discharge-limit"] = ems_wb_state[
            "battery-wallbox-discharge-limit"
        ]
        self._mydata["wallbox-enforce-power-assignment"] = ems_wb_state[
            "wallbox-enforce-power-assignment"
        ]

    async def _load_and_process_wallbox_data(
        self, include_optional: bool = False
    ) -> None:
        """Load and process wallbox data to existing data."""
        await self._load_and_process_wallbox_ems_settings()

        for wallbox in self.wallboxes:
            try:
                request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                    self.proxy.get_wallbox_data, wallbox["index"]
                )
            except HomeAssistantError as ex:
                _LOGGER.warning(
                    "Failed to load wallbox %s, not updating its data: %s",
                    wallbox["index"],
                    ex,
                )
                continue

            for key, value in request_data.items():
                formatted_key = re.sub(
                    r"(?<!^)(?=[A-Z])", "-", key
                ).lower()  # RegEx to convert from CamelCase to kebab-case
                if formatted_key == "plug-locked":
                    formatted_key = "plug-lock"
                    value = (
                        not value
                    )  # Inverse to match HA's Lock On/Off interpretation
                if formatted_key == "plugged":
                    formatted_key = "plug"
                if formatted_key == "schuko-on":
                    formatted_key = "schuko"
                if formatted_key == "sun-mode-on":
                    formatted_key = "sun-mode"
                if formatted_key == "charging-active":
                    formatted_key = "charging"
                wallbox_key = wallbox["key"]
                self._mydata[f"{wallbox_key}-{formatted_key}"] = value

            wallbox_key = wallbox["key"]
            diag_unique_ids = (
                f"{wallbox_key}_{wallbox_key}-diag-errors",
                f"{wallbox_key}_{wallbox_key}-diag-warnings",
                f"{wallbox_key}_{wallbox_key}-diag-temp-1",
                f"{wallbox_key}_{wallbox_key}-diag-temp-2",
            )
            if (
                include_optional
                and self.has_wallbox_capability(wallbox["index"], "wallbox_diag")
                and self._has_enabled_unique_ids(diag_unique_ids)
            ):
                try:
                    diag_data: dict[str, Any] = await self.hass.async_add_executor_job(
                        self.proxy.get_wallbox_diagnostics, wallbox["index"]
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"wallbox_diag_{wallbox['index']}",
                        f"Failed to load wallbox {wallbox['index']} diagnostics",
                        ex,
                    )
                else:
                    self._mydata[f"{wallbox_key}-diag-errors"] = diag_data.get(
                        "diag_errors"
                    )
                    self._mydata[f"{wallbox_key}-diag-warnings"] = diag_data.get(
                        "diag_warnings"
                    )
                    self._mydata[f"{wallbox_key}-diag-temp-1"] = diag_data.get(
                        "diag_temp_1"
                    )
                    self._mydata[f"{wallbox_key}-diag-temp-2"] = diag_data.get(
                        "diag_temp_2"
                    )

            phase_unique_ids = tuple(
                f"{wallbox_key}_{wallbox_key}-{suffix}"
                for suffix in (
                    "power-l1",
                    "power-l2",
                    "power-l3",
                    "energy-l1",
                    "energy-l2",
                    "energy-l3",
                    "active-phases",
                )
            )
            if (
                include_optional
                and self.has_wallbox_capability(wallbox["index"], "wallbox_phases")
                and self._has_enabled_unique_ids(phase_unique_ids)
            ):
                try:
                    phase_data: dict[str, Any] = await self.hass.async_add_executor_job(
                        self.proxy.get_wallbox_phase_data, wallbox["index"]
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"wallbox_phases_{wallbox['index']}",
                        f"Failed to load wallbox {wallbox['index']} phase data",
                        ex,
                    )
                else:
                    for key, value in phase_data.items():
                        self._mydata[f"{wallbox_key}-{key.replace('_', '-')}"] = value

            session_unique_ids = tuple(
                f"{wallbox_key}_{wallbox_key}-{suffix}"
                for suffix in (
                    "session-card",
                    "session-auth-type",
                    "session-status",
                    "session-energy",
                    "session-start",
                    "session-duration",
                )
            )
            if self.has_wallbox_capability(
                wallbox["index"], "wallbox_session"
            ) and self._has_enabled_unique_ids(session_unique_ids):
                try:
                    session_data: dict[
                        str, Any
                    ] = await self.hass.async_add_executor_job(
                        self.proxy.get_wallbox_session, wallbox["index"]
                    )
                except HomeAssistantError as ex:
                    self._log_loader_error(
                        f"wallbox_session_{wallbox['index']}",
                        f"Failed to load wallbox {wallbox['index']} session data",
                        ex,
                    )
                else:
                    if isinstance(session_data, dict):
                        self._store_wallbox_session(wallbox_key, session_data)

    def _store_wallbox_session(self, wallbox_key: str, data: dict[str, Any]) -> None:
        """Store mapped wallbox session values in coordinator data."""
        auth_data = data.get("auth_data")
        if isinstance(auth_data, str):
            auth_data = auth_data.strip() or None
        else:
            auth_data = None
        self._mydata[f"{wallbox_key}-session-card"] = auth_data
        self._mydata[f"{wallbox_key}-session-auth-type"] = _map_session_auth_type(
            data.get("auth_type")
        )
        self._mydata[f"{wallbox_key}-session-status"] = _map_session_status(
            data.get("status")
        )

        energy = data.get("charged_energy")
        if (
            isinstance(energy, (int, float))
            and not isinstance(energy, bool)
            and math.isfinite(energy)
        ):
            self._mydata[f"{wallbox_key}-session-energy"] = round(float(energy), 3)
        else:
            self._mydata[f"{wallbox_key}-session-energy"] = None

        self._mydata[f"{wallbox_key}-session-start"] = _session_start_from_ms(
            data.get("start_time")
        )
        self._mydata[f"{wallbox_key}-session-duration"] = _session_duration_from_ms(
            data.get("active_charge_time")
        )

    async def _load_timezone_settings(self) -> None:
        """Load the current timezone offset from the E3DC, using its local timezone data.

        Required to correctly retrieve power statistics for today.
        """
        tz_name: str = await self.hass.async_add_executor_job(self.proxy.get_timezone)

        tz_offset: int | None = None
        try:
            tz_info: pytz.timezone = await self.hass.async_add_executor_job(
                pytz.timezone, tz_name
            )
            dt_tmp: datetime = datetime.now(tz_info)
            tz_offset = int(dt_tmp.utcoffset().total_seconds())
        except pytz.UnknownTimeZoneError:
            _LOGGER.exception(
                "Failed to load timezone from E3DC, falling back to heuristics."
            )

        if tz_offset is None:
            # Fallback to compute the offset using current times from E3DC:
            ts_local: int = await self.hass.async_add_executor_job(self.proxy.get_time)
            ts_utc: int = await self.hass.async_add_executor_job(self.proxy.get_timeutc)
            delta: int = ts_local - ts_utc
            tz_offset = int(1800 * round(delta / 1800))

        self._mydata["e3dc_timezone"] = tz_name
        self._timezone_offset = tz_offset

    def _offset_seconds_at(self, when: datetime) -> int:
        """Return the device timezone offset in seconds at the given instant."""
        tz_name = self._mydata.get("e3dc_timezone")
        if isinstance(tz_name, str) and tz_name:
            try:
                tz_info: pytz.timezone = pytz.timezone(tz_name)
                aware = (
                    when.astimezone(tz_info)
                    if when.tzinfo is not None
                    else tz_info.localize(when)
                )
                offset = aware.utcoffset()
                if offset is not None:
                    return int(offset.total_seconds())
            except pytz.UnknownTimeZoneError:
                _LOGGER.debug("Unknown E3DC timezone %s, using stored offset", tz_name)
        return self._timezone_offset

    def _get_db_data_day_timestamp(self) -> int:
        """Get the encoded local start-of-day timestamp for the DB query."""
        today: datetime = start_of_local_day()
        offset = self._offset_seconds_at(today)
        today_ts = encode_db_timestamp(today, offset)
        _LOGGER.debug(
            "Midnight is %s, DB query timestamp is %s, applied offset: %s",
            today,
            today_ts,
            offset,
        )
        return today_ts

    def _get_db_data_period_window(self, period: str) -> tuple[int, int]:
        """Return encoded start and span for the current month or year."""
        today: datetime = start_of_local_day()
        if period == "year":
            local_start = today.replace(month=1, day=1)
            next_start = next_year_start(local_start)
        else:
            local_start = today.replace(day=1)
            next_start = next_month_start(local_start)
        return db_history_window(
            local_start,
            next_start,
            self._offset_seconds_at(local_start),
            self._offset_seconds_at(next_start),
        )

    def device_info(self) -> DeviceInfo:
        """Return default device info structure."""
        return DeviceInfo(
            manufacturer="E3DC",
            model=self.proxy.e3dc.model
            + (self._isFarmController and " Farm Controller" or ""),
            name=self.proxy.e3dc.model
            + (self._isFarmController and " Farm Controller" or ""),
            serial_number=self.proxy.e3dc.serialNumber,
            connections=(
                {(dr.CONNECTION_NETWORK_MAC, self.proxy.e3dc.macAddress)}
                if not self._isFarmController
                else set()
            ),
            identifiers={(DOMAIN, self.uid)},
            sw_version=self._sw_version,
            configuration_url="https://my.e3dc.com/",
        )

    async def async_set_weather_regulated_charge(self, enabled: bool) -> bool:
        """Enable or disable weather regulated charging."""
        _LOGGER.debug("Updating weather regulated chargsing to %s", enabled)

        try:
            self._update_guard_powersettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_weather_regulated_charge, enabled
            )
            self._mydata["pset-weatherregulationenabled"] = enabled
        finally:
            self._update_guard_powersettings = False

        _LOGGER.debug("Successfully updated weather regulated charging to %s", enabled)
        return True

    async def async_set_powersave(self, enabled: bool) -> bool:
        """Enable or disable SmartPower powersaving."""
        _LOGGER.debug("Updating powersaving to %s", enabled)

        try:
            self._update_guard_powersettings = True
            await self.hass.async_add_executor_job(self.proxy.set_powersave, enabled)
            self._mydata["pset-powersaving-enabled"] = enabled
        finally:
            self._update_guard_powersettings = False

        _LOGGER.debug("Updated powersaving to %s", enabled)
        return True

    async def async_set_emergency_power_reserve(self, energy_wh: int) -> bool:
        """Set the emergency power reserve in Wh."""
        _LOGGER.debug("Updating emergency power reserve to %s Wh", energy_wh)

        try:
            self._update_guard_emergency_power_reserve = True
            reserve: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.set_emergency_power_reserve, energy_wh
            )
            self._process_emergency_power_reserve(reserve)
        finally:
            self._update_guard_emergency_power_reserve = False

        _LOGGER.debug(
            "Successfully updated emergency power reserve to %s Wh", reserve["energy"]
        )
        return True

    async def async_set_battery_before_car_mode(self, enabled: bool) -> bool:
        """Enable or disable battery charge before car mode."""
        _LOGGER.debug("Updating battery before car mode to %s", enabled)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_battery_before_car_mode, enabled
            )
            self._mydata["battery-before-car-mode"] = enabled
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug("Successfully updated battery before car mode to %s", enabled)
        return True

    async def async_set_battery_to_car_mode(self, enabled: bool) -> bool:
        """Enable or disable battery charge car with battery mode."""
        _LOGGER.debug("Updating battery to car mode to %s", enabled)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_battery_to_car_mode, enabled
            )
            self._mydata["battery-to-car-mode"] = enabled
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug("Successfully updated battery to car mode to %s", enabled)
        return True

    async def async_set_battery_wallbox_discharge_limit(self, limit: int) -> bool:
        """Set the battery wallbox discharge limit (SoC limit)."""
        _LOGGER.debug("Updating battery wallbox discharge limit to %s%%", limit)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_battery_wallbox_discharge_limit, limit
            )
            self._mydata["battery-wallbox-discharge-limit"] = limit
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug(
            "Successfully updated battery wallbox discharge limit to %s%%", limit
        )
        return True

    async def async_set_wallbox_enforce_power_assignment(self, enforce: bool) -> bool:
        """Enable or disable wallbox enforce power assignment mode."""
        _LOGGER.debug("Updating wallbox enforce power assignment to %s", enforce)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_wallbox_enforce_power_assignment, enforce
            )
            self._mydata["wallbox-enforce-power-assignment"] = enforce
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug(
            "Successfully updated wallbox enforce power assignment to %s", enforce
        )
        return True

    async def async_set_wallbox_sun_mode(
        self, enabled: bool, wallbox_index: int
    ) -> bool:
        """Enable or disable wallbox sun mode."""
        _LOGGER.debug("Updating wallbox sun mode to %s", enabled)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_wallbox_sun_mode, enabled, wallbox_index
            )
            self._mydata["wallbox-sun-mode"] = enabled
        except Exception as ex:
            _LOGGER.error("Failed to set wallbox sun mode to %s: %s", enabled, ex)
            return False
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug("Successfully updated wallbox sun mode to %s", enabled)
        return True

    async def async_set_wallbox_schuko(self, enabled: bool, wallbox_index: int) -> bool:
        """Enable or disable wallbox schuko."""
        _LOGGER.debug("Updating wallbox schuko to %s", enabled)

        try:
            self._update_guard_wallboxsettings = True
            await self.hass.async_add_executor_job(
                self.proxy.set_wallbox_schuko, enabled, wallbox_index
            )
            self._mydata["wallbox-schuko"] = enabled
        except Exception as ex:
            _LOGGER.error("Failed to set wallbox schuko to %s: %s", enabled, ex)
            return False
        finally:
            self._update_guard_wallboxsettings = False

        _LOGGER.debug("Successfully updated wallbox schuko to %s", enabled)
        return True

    async def async_toggle_wallbox_phases(self, wallbox_index: int) -> bool:
        """Toggle the Wallbox Phases between 1 and 3."""
        _LOGGER.debug("Toggling the Wallbox Phases")

        try:
            await self.hass.async_add_executor_job(
                self.proxy.toggle_wallbox_phases, wallbox_index
            )
        except Exception as ex:
            _LOGGER.error("Failed to toggle wallbox phases: %s", ex)
            return False

        _LOGGER.debug("Successfully toggled wallbox phases")
        return True

    async def async_toggle_wallbox_charging(self, wallbox_index: int) -> bool:
        """Toggle the Wallbox charging state."""
        _LOGGER.debug("Toggling the Wallbox charging state")

        try:
            await self.hass.async_add_executor_job(
                self.proxy.toggle_wallbox_charging, wallbox_index
            )
        except Exception as ex:
            _LOGGER.error("Failed to toggle wallbox charging state: %s", ex)
            return False

        _LOGGER.debug("Successfully toggled wallbox charging state")
        return True

    async def async_clear_power_limits(self) -> None:
        """Clear any active power limit."""

        _LOGGER.debug("Clearing any active power limit.")

        # Call RSCP service.
        # no update guard necessary, as we're called from a service, not an entity
        await self.hass.async_add_executor_job(
            self.proxy.set_power_limits, False, None, None
        )

        _LOGGER.debug("Successfully cleared the power limits")

    async def async_set_wallbox_max_charge_current(
        self, current: int | None, wallbox_index: int
    ) -> None:
        """Set the wallbox max charge current."""

        # TODO: Add more refined way to deal with maximum charge current, right now it's hard coded to 32A. The max current is dependant on the local installations, many WBs are throttled at 16A, not 32A due to power grid restrictions.

        # Validate the argument
        if current is None or current <= 0:
            raise ServiceValidationError(
                "async_set_wallbox_max_charge_current must be called with a positive current value."
            )

        if wallbox_index < 0 or wallbox_index >= MAX_WALLBOXES_POSSIBLE:
            raise ServiceValidationError(
                "async_set_wallbox_max_charge_current must be called with a valid wallbox id."
            )

        upperCurrentLimit = self.getWallboxValue(wallbox_index, "upperCurrentLimit")
        if current > upperCurrentLimit:
            _LOGGER.warning(
                "Requested Wallbox current of %s is too high. Limiting current to %s",
                current,
                upperCurrentLimit,
            )
            current = upperCurrentLimit

        lowerCurrentLimit = self.getWallboxValue(wallbox_index, "lowerCurrentLimit")
        if current < lowerCurrentLimit:
            _LOGGER.warning(
                "Requested Wallbox current of %s is too low. Limiting current to %s",
                current,
                lowerCurrentLimit,
            )
            current = lowerCurrentLimit

        _LOGGER.debug("Setting wallbox max charge current to %s", current)

        await self.hass.async_add_executor_job(
            self.proxy.set_wallbox_max_charge_current, current, wallbox_index
        )

        _LOGGER.debug("Successfully set the wallbox max charge current to %s", current)

    async def async_set_power_limits(
        self, max_charge: int | None, max_discharge: int | None
    ) -> None:
        """Set the given power limits and enable them."""

        # Validate the arguments, at least one has to be set.
        if max_charge is None and max_discharge is None:
            raise ServiceValidationError(
                "async_set_power_limits must be called with at least one of "
                "max_charge or max_discharge."
            )

        if max_charge is not None and max_charge > self.proxy.e3dc.maxBatChargePower:
            _LOGGER.warning(
                "Limiting max_charge to %s", self.proxy.e3dc.maxBatChargePower
            )
            max_charge = self.proxy.e3dc.maxBatChargePower
        if (
            max_discharge is not None
            and max_discharge > self.proxy.e3dc.maxBatDischargePower
        ):
            _LOGGER.warning(
                "Limiting max_discharge to %s", self.proxy.e3dc.maxBatDischargePower
            )
            max_discharge = self.proxy.e3dc.maxBatDischargePower

        _LOGGER.debug(
            "Enabling power limits, max_charge: %s, max_discharge: %s",
            max_charge,
            max_discharge,
        )

        await self.hass.async_add_executor_job(
            self.proxy.set_power_limits, True, max_charge, max_discharge
        )

        _LOGGER.debug("Successfully set the power limits")

    async def async_manual_charge(self, charge_amount_wh: int) -> None:
        """Start manual charging the given amount, zero will stop charging."""

        # Validate the arguments
        if charge_amount_wh < 0:
            raise ServiceValidationError("Charge amount must be positive or zero.")

        _LOGGER.debug(
            "Starting manual charge of: %s Wh",
            charge_amount_wh,
        )

        # Call RSCP service.
        # no update guard necessary, as we're called from a service, not an entity
        await self.hass.async_add_executor_job(
            self.proxy.start_manual_charge, charge_amount_wh
        )

        _LOGGER.debug("Manual charging start command has been sent.")

    @callback
    def _shutdown_power_mode(self, _event: Event | None) -> None:
        """Handle shutdown event to stop power mode updates."""
        self._stop_power_mode()

    @callback
    def _stop_power_mode(self) -> None:
        """Stop the power mode updates."""
        if self._stop_set_power_mode is not None:
            _LOGGER.debug("Stopping power mode")
            self._stop_set_power_mode()
            self._stop_set_power_mode = None
        self._mydata["set-power-mode"] = SetPowerMode.NORMAL.value
        self._mydata["set-power-value"] = None

    async def _async_refresh_power_mode(self, _now: datetime) -> None:
        """Refresh the power mode unless a set power request is still running."""
        if self._set_power_lock.locked():
            _LOGGER.debug("Set power request still running, skipping refresh")
            return
        await self._async_set_power()

    async def _async_set_power(self) -> None:
        """Set the power mode and value based on the current state.

        Mode and value are read again before every attempt, so a delayed retry
        never sends an outdated target or restarts a power mode that has been
        stopped in the meantime.
        """
        async with self._set_power_lock:
            retries = 3
            delays = iter(_SET_POWER_ALREADY_IN_USE_RETRY_DELAYS)
            while True:
                mode = self._mydata["set-power-mode"]
                value = self._mydata["set-power-value"]
                if mode == SetPowerMode.NORMAL.value:
                    _LOGGER.debug("Power mode is normal, not sending set power")
                    return

                _LOGGER.debug(
                    "Setting power mode: %s at %s W",
                    SetPowerMode.get_enum(mode).name,
                    value,
                )
                try:
                    await self.hass.async_add_executor_job(
                        self.proxy.set_power_mode, int(mode), value, retries
                    )
                    break
                except E3DCAlreadyInUseError as ex:
                    delay = next(delays, None)
                    if delay is None:
                        _LOGGER.warning("Failed set power mode: %s", ex)
                        return
                    _LOGGER.debug(
                        "E3DC rejected set power with RSCP_ERR_ALREADY_IN_USE, "
                        "retrying in %.1f s",
                        delay,
                    )
                    # Immediate retries never got past ALREADY_IN_USE and each
                    # one costs a reconnect, so delayed attempts are sent once.
                    retries = 0
                    await asyncio.sleep(delay)
                except HomeAssistantError as ex:
                    _LOGGER.warning("Failed set power mode: %s", ex)
                    return

            try:
                power_mode_str: str = str(
                    await self.hass.async_add_executor_job(self.proxy.get_power_mode)
                )
            except HomeAssistantError as ex:
                _LOGGER.warning("Failed set power mode: %s", ex)
                return
            if PowerMode.has_value(str(power_mode_str)):
                self._mydata["power-mode"] = power_mode_str
            else:
                _LOGGER.debug("Unknown power mode %s", power_mode_str)
                self._mydata["power-mode"] = f"Power mode {power_mode_str}"

    async def async_set_power_mode(self, mode: SetPowerMode, value: int | None) -> None:
        """Set the power mode and value."""
        self._mydata["set-power-mode"] = mode.value
        self._mydata["set-power-value"] = value

        if mode == SetPowerMode.NORMAL and self._stop_set_power_mode is not None:
            self._stop_power_mode()
        else:
            if mode != SetPowerMode.NORMAL:
                _LOGGER.debug("Starting power mode")
                await self._async_set_power()
                # A normal mode request may have arrived while we were waiting.
                if (
                    self._stop_set_power_mode is None
                    and self._mydata["set-power-mode"] != SetPowerMode.NORMAL.value
                ):
                    self._stop_set_power_mode = async_track_time_interval(
                        self.hass,
                        self._async_refresh_power_mode,
                        timedelta(seconds=10),
                        cancel_on_shutdown=True,
                    )

    async def _async_proxy_set(
        self,
        description: str,
        func: Any,
        *args: Any,
        data_key: str | None = None,
        data_value: Any = None,
    ) -> None:
        """Run a write command and surface failures to the entity layer."""
        try:
            result = await self.hass.async_add_executor_job(func, *args)
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to %s: %s", description, ex)
            raise HomeAssistantError(f"Failed to {description}: {ex}") from ex
        if result is False:
            _LOGGER.error("Failed to %s: device rejected command", description)
            raise HomeAssistantError(
                f"Failed to {description}: device rejected command"
            )
        if data_key is not None:
            self._mydata[data_key] = data_value

    # ── Configuration controls ───────────────────────────────────────

    async def async_set_peak_shaving_power(self, power: int) -> None:
        """Set peak shaving power limit."""
        await self._async_proxy_set(
            "set peak shaving power",
            self.proxy.set_peak_shaving_power,
            power,
            data_key="ems-peak-shaving-power",
            data_value=power,
        )

    async def async_set_ep_delay(self, delay: int) -> None:
        """Set emergency power delay in seconds."""
        await self._async_proxy_set(
            "set emergency power delay",
            self.proxy.set_ep_delay,
            delay,
            data_key="ems-ep-delay",
            data_value=delay,
        )

    async def async_set_regulator_mode(self, mode: int) -> None:
        """Set the regulator mode."""
        await self._async_proxy_set(
            "set regulator mode",
            self.proxy.set_regulator_mode,
            mode,
            data_key="ems-regulator-mode",
            data_value=str(mode),
        )

    async def async_set_regulator_strategy(self, strategy: int) -> None:
        """Set the regulator strategy."""
        await self._async_proxy_set(
            "set regulator strategy",
            self.proxy.set_regulator_strategy,
            strategy,
            data_key="ems-regulator-strategy",
            data_value=str(strategy),
        )

    async def async_set_generator_mode(self, mode: int) -> None:
        """Set the generator mode (write-only, no read-back tag exists)."""
        await self._async_proxy_set(
            "set generator mode",
            self.proxy.set_generator_mode,
            mode,
            data_key="ems-generator-mode",
            data_value=str(mode),
        )

    async def async_set_error_buzzer(self, enabled: bool) -> None:
        """Enable or disable the error buzzer."""
        await self._async_proxy_set(
            "set error buzzer",
            self.proxy.set_error_buzzer_enabled,
            enabled,
            data_key="ems-error-buzzer",
            data_value=enabled,
        )

    async def async_set_pvi_device_silence(self, silent: bool) -> None:
        """Enable or disable PVI device silence."""
        await self._async_proxy_set(
            "set PVI device silence",
            self.proxy.set_pvi_device_silence,
            silent,
            data_key="pvi-device-silence",
            data_value=silent,
        )

    async def async_set_battery_training_mode(self, enabled: bool) -> None:
        """Enable or disable battery training mode."""
        await self._async_proxy_set(
            "set battery training mode",
            self.proxy.set_battery_training_mode,
            enabled,
            data_key="bat-training-mode",
            data_value=enabled,
        )

    async def async_set_ep_wallbox_allow(self, allow: bool) -> None:
        """Set whether wallbox is allowed during emergency power."""
        await self._async_proxy_set(
            "set EP wallbox allow",
            self.proxy.set_ep_wallbox_allow,
            allow,
            data_key="ems-ep-wallbox-allow",
            data_value=allow,
        )

    async def async_set_wallbox_auto_phase_switch(
        self, enabled: bool, wallbox_index: int
    ) -> None:
        """Enable or disable automatic phase switching for a wallbox."""
        data_key = None
        for wallbox in self._wallboxes:
            if wallbox["index"] == wallbox_index:
                data_key = f"{wallbox['key']}-auto-phase-switch"
                break
        await self._async_proxy_set(
            "set wallbox auto phase switch",
            self.proxy.set_wallbox_auto_phase_switch,
            enabled,
            wallbox_index,
            data_key=data_key,
            data_value=enabled,
        )

    def _wallbox_data_key(self, wallbox_index: int, suffix: str) -> str | None:
        """Return the coordinator data key for a per-wallbox setting."""
        for wallbox in self._wallboxes:
            if wallbox["index"] == wallbox_index:
                return f"{wallbox['key']}-{suffix}"
        return None

    async def async_set_wallbox_auth_required(
        self, enabled: bool, wallbox_index: int
    ) -> None:
        """Enable or disable charge authorization for a wallbox."""
        await self._async_proxy_set(
            "set wallbox charge authorization",
            self.proxy.set_wallbox_auth_required,
            enabled,
            wallbox_index,
            data_key=self._wallbox_data_key(wallbox_index, "charge-authorization"),
            data_value=enabled,
        )

    async def async_set_wallbox_rfid_reader_enabled(
        self, enabled: bool, wallbox_index: int
    ) -> None:
        """Enable or disable the RFID reader of a wallbox."""
        await self._async_proxy_set(
            "set wallbox RFID reader",
            self.proxy.set_wallbox_rfid_reader_enabled,
            enabled,
            wallbox_index,
            data_key=self._wallbox_data_key(wallbox_index, "rfid-reader"),
            data_value=enabled,
        )

    async def async_set_pvi_derate_to_power(self, power: int) -> None:
        """Derate the PVI to a specific power limit (write-only)."""
        await self._async_proxy_set(
            "set PVI derate power",
            self.proxy.set_pvi_derate_to_power,
            power,
            data_key="pvi-derate-to-power",
            data_value=power,
        )

    def is_farm_controller(self) -> bool:
        """Return whether the device is a farm controller."""
        return self._isFarmController
