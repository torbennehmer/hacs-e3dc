"""Coordinator for E3DC integration."""

import asyncio
from datetime import timedelta, datetime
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
from homeassistant.util.dt import as_timestamp, start_of_local_day
from homeassistant.helpers import device_registry as dr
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

from .e3dc_proxy import E3DCProxy
from .battery_manager import E3DCBatteryManager, E3DCBattery, E3DCBatteryPack

_LOGGER = logging.getLogger(__name__)
_STAT_REFRESH_INTERVAL = 60
_MEDIUM_REFRESH_INTERVAL = 60
_SLOW_REFRESH_INTERVAL = 300
_MAX_CAPABILITY_RETRY_INTERVAL = 900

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


def _capability_value_valid(value: Any) -> bool:
    """Return True if a capability probe returned a usable value.

    The E3DC answers unsupported tags either with an error (handled by the
    caller) or with a placeholder value such as a subnormal float
    (e.g. ``2.8e-43``). Those placeholders are treated as "not supported".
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
        # Reject subnormal/uninitialised floats.
        if number != 0.0 and abs(number) < 1e-6:
            return False
        return True
    if isinstance(value, dict):
        return any(_capability_value_valid(item) for item in value.values())
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _is_transient_capability_error(ex: Exception) -> bool:
    """Return True for errors that do not prove a feature is unsupported.

    pye3dc raises ``NotAvailableError`` (wrapped as "E3DC not available") when
    the device explicitly answers with ``RSCP_ERR_NOT_AVAILABLE`` - that is the
    only definitive "tag not supported" response. Every other error (send
    failures, timeouts, unexpected parsing/protocol errors) is ambiguous and
    may be caused by a temporary hiccup, so it is retried and never cached as
    definitively unsupported.
    """
    return "E3DC not available" not in str(ex)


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
        self.config_entry: ConfigEntry = config_entry
        self._wallboxes: list[E3DCWallbox] = []
        self._sgready_available: bool = False
        self._timezone_offset: int = 0
        self._next_stat_update: float = 0
        self._pvi_temperature_count: int = 0
        self._isFarmController: bool = config_entry.data.get("farmcontroller", False)
        self._hub_device_id: str | None = None
        # Capability flags detected once at connect time. Used to only create
        # entities the device actually supports and to skip unsupported RSCP
        # calls during polling (avoids retry timeouts on models that don't
        # implement a given tag). ``None`` means the probe failed transiently
        # and no conclusion about device support could be drawn.
        self._capabilities: dict[str, bool | None] = {}
        self._wallbox_capabilities: dict[int, dict[str, bool | None]] = {}
        self._pending_capability_probes: dict[str, Any] = {}
        self._pending_wallbox_probes: dict[tuple[int, str], tuple[Any, Any]] = {}
        self._capability_retry_ready_at: float = 0
        self._capability_retry_attempts: int = 0
        self._network_info: dict[str, Any] | None = None
        self._next_slow_update: float = 0
        self._next_medium_update: float = 0
        self._warned_loaders: set[str] = set()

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
        attempts: int = 3,
    ) -> bool | None:
        """Run one capability probe with retries for transient failures."""
        for attempt in range(attempts):
            try:
                result = await self.hass.async_add_executor_job(func)
            except HomeAssistantError as ex:
                if _is_transient_capability_error(ex):
                    if attempt < attempts - 1:
                        _LOGGER.debug(
                            "Capability probe '%s' failed transiently (attempt %s), retrying: %s",
                            name,
                            attempt + 1,
                            ex,
                        )
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    _LOGGER.debug(
                        "Capability probe '%s' failed transiently and could not be "
                        "determined, will retry later: %s",
                        name,
                        ex,
                    )
                    return None
                _LOGGER.debug("Capability '%s' not supported: %s", name, ex)
                return False
            except Exception as ex:  # noqa: BLE001 - never fail setup on a probe
                _LOGGER.debug("Capability probe '%s' failed: %s", name, ex)
                return None
            return validator(result)
        return None

    async def _probe_wallbox_capability(
        self,
        wallbox_index: int,
        name: str,
        func: Any,
        validator: Any,
        attempts: int = 3,
    ) -> bool | None:
        """Run one per-wallbox capability probe with transient retries."""
        result: bool | None = None
        for attempt in range(attempts):
            try:
                data = await self.hass.async_add_executor_job(func)
            except HomeAssistantError as ex:
                if _is_transient_capability_error(ex):
                    if attempt < attempts - 1:
                        _LOGGER.debug(
                            "Wallbox %s capability '%s' failed transiently "
                            "(attempt %s), retrying: %s",
                            wallbox_index,
                            name,
                            attempt + 1,
                            ex,
                        )
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    _LOGGER.debug(
                        "Wallbox %s capability '%s' could not be determined "
                        "transiently: %s",
                        wallbox_index,
                        name,
                        ex,
                    )
                    result = None
                    break
                _LOGGER.debug(
                    "Wallbox %s capability '%s' not supported: %s",
                    wallbox_index,
                    name,
                    ex,
                )
                result = False
                break
            except Exception as ex:  # noqa: BLE001 - never fail setup on a probe
                _LOGGER.debug(
                    "Wallbox %s capability probe '%s' failed: %s",
                    wallbox_index,
                    name,
                    ex,
                )
                result = None
                break
            result = validator(data)
            break
        self._wallbox_capabilities.setdefault(wallbox_index, {})[name] = result
        return result

    async def _async_detect_capabilities(self) -> None:
        """Detect which optional RSCP features the device supports.

        Runs once at connect time. Each probe is a single, cheap request; a
        failing tag (unsupported on this model) marks the capability as False
        so polling skips it and no entities are created for it. Transient
        communication errors are cached as None instead of False and retried
        with backoff on the medium refresh interval.
        """
        self._capabilities = {}
        self._pending_capability_probes = {}
        self._capability_retry_attempts = 0
        self._network_info = None
        self._capability_retry_ready_at = time() + _MEDIUM_REFRESH_INTERVAL
        probes: list[tuple[str, Any]] = []

        def _dcdc() -> Any:
            data = self.proxy.get_dcdc_data(0)
            return data.get("state")

        def _network_info() -> Any:
            result = self.proxy.get_network_info()
            self._network_info = result
            return result

        probes.append(("dcdc", _dcdc))
        if not self._isFarmController:
            probes.append(("pvi_extended", self.proxy.get_pvi_on_grid))
        probes.extend(
            [
                ("sys_fs_usage", self.proxy.get_fs_usage),
                ("sys_network", _network_info),
                ("sys_server", self.proxy.get_server_online_status),
                ("sys_update", self.proxy.get_update_status),
                ("battery_cells", self.proxy.get_battery_cell_voltage_range),
                ("battery_bpm", self.proxy.get_battery_internals),
                ("ems_remaining", self.proxy.get_remaining_battery_power),
                ("ems_limits", self.proxy.get_used_charge_discharge_limits),
                ("generator", self.proxy.get_generator_state),
                ("ep_reserve", self.proxy.get_ep_reserve),
                ("peak_shaving", self.proxy.get_peak_shaving_power),
                ("ep_delay", self.proxy.get_ep_delay),
                ("max_fuse_power", self.proxy.get_max_fuse_power),
                ("connected_power", self.proxy.get_connected_power),
            ]
        )

        for name, func in probes:
            result = await self._probe_capability(name, func)
            self._capabilities[name] = result
            if result is None:
                self._pending_capability_probes[name] = func

        _LOGGER.debug("Detected capabilities: %s", self._capabilities)

    async def _async_retry_unknown_capabilities(self) -> None:
        """Retry probes that failed transiently, with capped backoff.

        If a retry resolves a supported feature, the config entry is reloaded
        so the entity platforms can create the previously missing entities.
        Probes that still fail transiently stay pending instead of being
        cached as unsupported; explicit "not available" answers resolve to
        ``False`` immediately.
        """
        if (
            not self._pending_capability_probes and not self._pending_wallbox_probes
        ) or time() < self._capability_retry_ready_at:
            return

        resolved_supported = False
        for name, func in list(self._pending_capability_probes.items()):
            result = await self._probe_capability(name, func, attempts=1)
            if result is None:
                _LOGGER.debug(
                    "Capability '%s' still unavailable transiently, retrying later",
                    name,
                )
                continue
            self._capabilities[name] = result
            self._pending_capability_probes.pop(name, None)
            if result is True:
                resolved_supported = True

        for (wallbox_index, name), (func, validator) in list(
            self._pending_wallbox_probes.items()
        ):
            result = await self._probe_wallbox_capability(
                wallbox_index,
                name,
                func,
                validator,
                attempts=1,
            )
            if result is None:
                _LOGGER.debug(
                    "Wallbox %s capability '%s' still unavailable transiently, "
                    "retrying later",
                    wallbox_index,
                    name,
                )
                continue
            self._pending_wallbox_probes.pop((wallbox_index, name), None)
            if result is True:
                resolved_supported = True

        self._update_aggregate_wallbox_capabilities()

        if self._pending_capability_probes or self._pending_wallbox_probes:
            self._capability_retry_attempts += 1
            delay = min(
                _MEDIUM_REFRESH_INTERVAL * (2 ** (self._capability_retry_attempts - 1)),
                _MAX_CAPABILITY_RETRY_INTERVAL,
            )
            self._capability_retry_ready_at = time() + delay
        if resolved_supported:
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    def has_capability(self, name: str) -> bool:
        """Return True if the device supports the given optional feature."""
        return self._capabilities.get(name) is True

    def has_wallbox_capability(self, wallbox_index: int, name: str) -> bool:
        """Return True if the given wallbox supports an optional feature."""
        return self._wallbox_capabilities.get(wallbox_index, {}).get(name) is True

    def _update_aggregate_wallbox_capabilities(self) -> None:
        """Refresh aggregate capability flags from per-wallbox probe results."""
        wallbox_capability_names = (
            "wallbox_phases",
            "wallbox_diag",
            "wallbox_auto_phase",
        )
        for name in wallbox_capability_names:
            values = [caps.get(name) for caps in self._wallbox_capabilities.values()]
            if any(value is True for value in values):
                self._capabilities[name] = True
            elif any(value is None for value in values):
                self._capabilities[name] = None
            else:
                self._capabilities[name] = False

    async def async_detect_wallbox_capabilities(self) -> None:
        """Detect optional capabilities separately for every wallbox.

        Wallboxes are identified after the initial connect, so this runs once
        right after :meth:`async_identify_wallboxes` and before the entity
        platforms are set up.
        """
        wallbox_capability_names = (
            "wallbox_phases",
            "wallbox_diag",
            "wallbox_auto_phase",
        )
        for name in wallbox_capability_names:
            self._capabilities[name] = None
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

        for wallbox in self._wallboxes:
            wallbox_index = wallbox["index"]

            def _phases(idx: int = wallbox_index) -> Any:
                return self.proxy.get_wallbox_phase_data(idx)

            def _diagnostics(idx: int = wallbox_index) -> Any:
                return self.proxy.get_wallbox_diagnostics(idx)

            def _auto_phase(idx: int = wallbox_index) -> Any:
                return self.proxy.get_wallbox_auto_phase_switch(idx)

            probe_specs = (
                ("wallbox_phases", _phases, _phases_valid),
                ("wallbox_diag", _diagnostics, _diag_valid),
                (
                    "wallbox_auto_phase",
                    _auto_phase,
                    _capability_value_valid,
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

        # Aggregate flags remain available for diagnostics and backwards
        # compatibility. Entity creation and polling use the per-wallbox flags.
        self._update_aggregate_wallbox_capabilities()

        # Wallboxes are only known after the first refresh. Trigger the next
        # poll to read their slow settings and optional data immediately.
        self._next_slow_update = 0
        self._next_medium_update = 0

        _LOGGER.debug(
            "Detected per-wallbox capabilities: %s (aggregate: %s)",
            self._wallbox_capabilities,
            {name: self._capabilities.get(name) for name in wallbox_capability_names},
        )

    @property
    def capabilities(self) -> dict[str, bool | None]:
        """Return the detected capability flags."""
        return self._capabilities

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
        self._mydata["sys-subnet-mask"] = network_data.get("subnet_mask")
        self._mydata["sys-gateway"] = network_data.get("gateway")
        self._mydata["sys-dns"] = network_data.get("dns")
        self._mydata["sys-dhcp-status"] = network_data.get("dhcp_status")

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

        slow_due = time() >= self._next_slow_update
        medium_due = slow_due or time() >= self._next_medium_update

        if self._update_guard_wallboxsettings is False:
            if self.wallboxes:
                _LOGGER.debug("Polling wallbox")
                await self._load_and_process_wallbox_data(include_optional=medium_due)
            else:
                _LOGGER.debug("Skipping wallbox poll, no wallboxes configured")
        else:
            _LOGGER.debug("Not polling wallbox, they are updating right now")

        if self.create_battery_devices:
            _LOGGER.debug("Polling battery data")
            await self.battery_manager.async_load_and_process_battery_data()

        if medium_due:
            await self._async_retry_unknown_capabilities()

            _LOGGER.debug("Polling DCDC converter data")
            await self._load_and_process_dcdc_data()

            _LOGGER.debug("Polling PVI extended data")
            await self._load_and_process_pvi_extended(
                include_power=True, include_energy=slow_due
            )

            _LOGGER.debug("Polling system info extended data")
            await self._load_and_process_system_info_extended(
                include_server=True, include_slow=slow_due
            )

            _LOGGER.debug("Polling battery extended data")
            await self._load_and_process_battery_extended(
                include_cells=True, include_bpm=True
            )

            _LOGGER.debug("Polling remaining battery power")
            await self._load_and_process_remaining_battery_power()

            _LOGGER.debug("Polling generator state")
            await self._load_and_process_generator_state()

        if slow_due and medium_due:
            _LOGGER.debug("Polling EMS limits data")
            await self._load_and_process_ems_limits()

        if slow_due:
            _LOGGER.debug("Polling EMS extended settings")
            await self._load_and_process_ems_extended()
            self._next_slow_update = time() + _SLOW_REFRESH_INTERVAL
        if medium_due:
            self._next_medium_update = time() + _MEDIUM_REFRESH_INTERVAL

        # Only poll power statstics once per minute. E3DC updates it only once per 15
        # minutes anyway, this should be a good compromise to get the metrics shortly
        # before the end of the day.
        if self._next_stat_update < time():
            _LOGGER.debug("Polling DB power metrics (day/month/year)")
            await self._load_and_process_db_data_today()
            await self._load_and_process_db_data_timespan("MONTH", "db-month")
            await self._load_and_process_db_data_timespan("YEAR", "db-year")
            self._next_stat_update = time() + _STAT_REFRESH_INTERVAL
            # TODO: Reduce interval further, but take start_ts into account to get an
            # end of day reading of the metric.
        else:
            _LOGGER.debug("Skipping power metrics poll.")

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

    async def _load_and_process_db_data_timespan(
        self, timespan: str, prefix: str
    ) -> None:
        """Load and process DB statistics for MONTH or YEAR."""
        try:
            db_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_db_data_timespan, timespan
            )
        except HomeAssistantError as ex:
            _LOGGER.warning(
                "Failed to load %s stats, not updating data: %s", timespan.lower(), ex
            )
            return

        if not db_data:
            _LOGGER.debug("Empty %s DB stats response, keeping previous data", timespan)
            return

        self._apply_db_data(prefix, db_data)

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

    async def _load_and_process_dcdc_data(self) -> None:
        """Load and process DC-DC converter status data."""
        if not self.has_capability("dcdc"):
            return
        try:
            request_data: dict[str, Any] = await self.hass.async_add_executor_job(
                self.proxy.get_dcdc_data
            )
        except HomeAssistantError as ex:
            self._log_loader_error("dcdc", "Failed to load DCDC data", ex)
            return

        self._mydata["dcdc-state"] = request_data.get("state")
        self._mydata["dcdc-substate"] = request_data.get("substate")
        self._mydata["dcdc-u-bat"] = request_data.get("u_bat")
        self._mydata["dcdc-u-dcl"] = request_data.get("u_dcl")
        self._mydata["dcdc-i-bat"] = request_data.get("i_bat")
        self._mydata["dcdc-i-dcl"] = request_data.get("i_dcl")
        self._mydata["dcdc-p-bat"] = request_data.get("p_bat")
        self._mydata["dcdc-p-dcl"] = request_data.get("p_dcl")

    async def _load_and_process_pvi_extended(
        self, include_power: bool = True, include_energy: bool = False
    ) -> None:
        """Load PVI on-grid status, last error, apparent/reactive power."""
        if self._isFarmController or not self.has_capability("pvi_extended"):
            return
        if include_power:
            try:
                on_grid_data = await self.hass.async_add_executor_job(
                    self.proxy.get_pvi_on_grid
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "pvi_on_grid", "Failed to load PVI on-grid data", ex
                )
                on_grid_data = None
            if on_grid_data is not None:
                self._mydata["pvi-on-grid"] = on_grid_data.get("on_grid")
                raw_error = on_grid_data.get("last_error")
                state, attrs = self._decode_pvi_error(raw_error)
                self._mydata["pvi-last-error"] = state
                if attrs:
                    self._mydata["pvi-last-error-attributes"] = attrs

            try:
                power_data = await self.hass.async_add_executor_job(
                    self.proxy.get_pvi_apparent_reactive_power
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "pvi_power", "Failed to load PVI apparent/reactive power", ex
                )
            else:
                for key, value in power_data.items():
                    self._mydata[f"pvi-{key}"] = value

        if not include_energy:
            return
        try:
            energy_data = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_ac_energy_all
            )
        except HomeAssistantError as ex:
            self._log_loader_error("pvi_energy", "Failed to load PVI AC energy", ex)
            return
        for key, value in energy_data.items():
            self._mydata[f"pvi-ac-{key}"] = value

    @staticmethod
    def _decode_pvi_error(raw: Any) -> tuple[Any, dict[str, Any] | None]:
        """Decode ``PVI_LAST_ERROR`` (format ``"3  [00000000]"``).

        The number before the brackets is an internal error counter, the hex
        value in brackets is the error bit field (``00000000`` = no error).
        Returns the sensor state (``ok`` when clean) and optional attributes.
        """
        if not isinstance(raw, str):
            return raw, None
        match = re.match(r"^\s*(\d+)\s*\[\s*(?:0x)?([0-9A-Fa-f]+)\s*\]", raw)
        if not match:
            return raw, {"raw": raw}
        counter = int(match.group(1))
        status = int(match.group(2), 16)
        attrs = {
            "raw": raw,
            "error_counter": counter,
            "error_status": f"0x{status:08x}",
            "error_active": status != 0,
        }
        return ("ok" if status == 0 else raw), attrs

    async def _load_and_process_system_info_extended(
        self, include_server: bool = True, include_slow: bool = False
    ) -> None:
        """Load server status, and filesystem/update info on slow refresh."""
        if include_server and self.has_capability("sys_server"):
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
        if self.has_capability("sys_fs_usage"):
            try:
                fs_data = await self.hass.async_add_executor_job(
                    self.proxy.get_fs_usage
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "sys_fs_usage", "Failed to load filesystem usage", ex
                )
            else:
                for key, value in fs_data.items():
                    self._mydata[f"sys-{key}"] = value
        if self.has_capability("sys_update"):
            try:
                update_status = await self.hass.async_add_executor_job(
                    self.proxy.get_update_status
                )
            except HomeAssistantError as ex:
                self._log_loader_error("sys_update", "Failed to load update status", ex)
            else:
                self._mydata["sys-update-status"] = update_status

    async def _load_and_process_battery_extended(
        self, include_cells: bool = True, include_bpm: bool = False
    ) -> None:
        """Load battery cell voltages and BPM status."""
        if include_cells and self.has_capability("battery_cells"):
            try:
                cell_data = await self.hass.async_add_executor_job(
                    self.proxy.get_battery_cell_voltage_range
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "battery_cells", "Failed to load battery cell voltages", ex
                )
            else:
                self._mydata["bat-max-cell-voltage"] = cell_data.get("max_cell_voltage")
                self._mydata["bat-min-cell-voltage"] = cell_data.get("min_cell_voltage")
        if include_bpm and self.has_capability("battery_bpm"):
            try:
                internals = await self.hass.async_add_executor_job(
                    self.proxy.get_battery_internals
                )
            except HomeAssistantError as ex:
                self._log_loader_error(
                    "battery_bpm", "Failed to load battery BPM status", ex
                )
            else:
                self._mydata["bat-bpm-status"] = internals.get("bpm_status")

    async def _load_and_process_remaining_battery_power(self) -> None:
        """Load remaining battery charge/discharge power."""
        if not self.has_capability("ems_remaining"):
            return
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_remaining_battery_power
            )
        except HomeAssistantError as ex:
            self._log_loader_error(
                "ems_remaining", "Failed to load remaining battery power", ex
            )
            return
        self._mydata["ems-remaining-charge-power"] = data.get("remaining_charge_power")
        self._mydata["ems-remaining-discharge-power"] = data.get(
            "remaining_discharge_power"
        )

    async def _load_and_process_ems_limits(self) -> None:
        """Load used charge/discharge limits."""
        if not self.has_capability("ems_limits"):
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

    async def _load_and_process_generator_state(self) -> None:
        """Load generator state."""
        if not self.has_capability("generator"):
            return
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_generator_state
            )
        except HomeAssistantError as ex:
            self._log_loader_error("generator", "Failed to load generator state", ex)
            return
        self._mydata["ems-generator-state"] = bool(data.get("generator_state"))

    async def _load_and_process_ems_extended(self) -> None:
        """Load slowly changing read-only EMS settings."""
        readers: tuple[tuple[str, str, Any], ...] = (
            ("ep_reserve", "ems-ep-reserve", self.proxy.get_ep_reserve),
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
            if not self.has_capability(capability):
                continue
            try:
                value = await self.hass.async_add_executor_job(getter)
            except HomeAssistantError as ex:
                self._log_loader_error(key, f"Failed to load {key}", ex)
                continue
            self._mydata[key] = value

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
        self, include_optional: bool = True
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
            if include_optional and self.has_wallbox_capability(
                wallbox["index"], "wallbox_diag"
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

            if include_optional and self.has_wallbox_capability(
                wallbox["index"], "wallbox_phases"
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
            tz_offset = dt_tmp.utcoffset().seconds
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

    def _get_db_data_day_timestamp(self) -> int:
        """Get the start-of-day timestamp for the daily DB query."""
        today: datetime = start_of_local_day()
        today_ts: int = int(as_timestamp(today))
        _LOGGER.debug(
            "Local midnight is %s, DB query timestamp is %s (device timezone offset: %s)",
            today,
            today_ts,
            self._timezone_offset,
        )
        # start_of_local_day() already represents local midnight as a proper
        # UTC epoch. Adding the timezone offset again produced a timestamp one
        # hour in the future for CET right after midnight, causing the E3DC to
        # reject the daily query with a communication error until the offset
        # had elapsed.
        return today_ts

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

    async def _async_set_power(self, keepAlive: bool = True) -> None:
        """Set the power mode and value based on the current state."""
        _LOGGER.debug(
            "Setting power mode: %s at %s W",
            SetPowerMode.get_enum(self._mydata["set-power-mode"]).name,
            self._mydata["set-power-value"],
        )

        try:
            await self.hass.async_add_executor_job(
                self.proxy.set_power_mode,
                int(self._mydata["set-power-mode"]),
                self._mydata["set-power-value"],
            )
            power_mode_str: str = str(self.proxy.get_power_mode())
            if PowerMode.has_value(str(power_mode_str)):
                self._mydata["power-mode"] = power_mode_str
            else:
                _LOGGER.debug("Unknown power mode %s", power_mode_str)
                self._mydata["power-mode"] = f"Power mode {power_mode_str}"
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed set power mode: %s", ex)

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
                if self._stop_set_power_mode is None:
                    self._stop_set_power_mode = async_track_time_interval(
                        self.hass,
                        self._async_set_power,
                        timedelta(seconds=10),
                        cancel_on_shutdown=True,
                    )

    def is_farm_controller(self) -> bool:
        """Return whether the device is a farm controller."""
        return self._isFarmController
