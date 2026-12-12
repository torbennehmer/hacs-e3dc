"""Coordinator for E3DC integration."""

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
        return True
    if isinstance(value, str):
        return bool(value.strip())
    return True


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
        # implement a given tag).
        self._capabilities: dict[str, bool] = {}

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
            cast(dict[str, Any], self.device_info()),
        )

        await self._load_timezone_settings()

        await self._async_detect_capabilities()

    async def _async_detect_capabilities(self) -> None:
        """Detect which optional RSCP features the device supports.

        Runs once at connect time. Each probe is a single, cheap request; a
        failing tag (unsupported on this model) marks the capability as False
        so polling skips it and no entities are created for it.
        """
        self._capabilities = {}

        def probe(name: str, func) -> None:
            try:
                result = func()
                self._capabilities[name] = _capability_value_valid(result)
            except HomeAssistantError as ex:
                _LOGGER.debug("Capability '%s' not supported: %s", name, ex)
                self._capabilities[name] = False
            except Exception as ex:  # noqa: BLE001 - never fail setup on a probe
                _LOGGER.debug("Capability probe '%s' failed: %s", name, ex)
                self._capabilities[name] = False

        # DC/DC converter present (state string available)
        def _dcdc():
            data = self.proxy.get_dcdc_data(0)
            return data.get("state")

        probe("dcdc", _dcdc)
        probe("regulator", self.proxy.get_supported_regulator_modes)
        probe("generator", self.proxy.get_generator_state)
        probe("peak_shaving", self.proxy.get_peak_shaving_power)
        probe("ep_reserve", self.proxy.get_ep_reserve)
        probe("ep_delay", self.proxy.get_ep_delay)
        probe("max_fuse_power", self.proxy.get_max_fuse_power)
        probe("connected_power", self.proxy.get_connected_power)
        probe("ep_wallbox", self.proxy.get_ep_wallbox_allow)

        _LOGGER.debug("Detected capabilities: %s", self._capabilities)

    def has_capability(self, name: str) -> bool:
        """Return True if the device supports the given optional feature."""
        return bool(self._capabilities.get(name, False))

    async def async_detect_wallbox_capabilities(self) -> None:
        """Detect optional per-wallbox features (per-phase metering).

        Wallboxes are identified after the initial connect, so this runs once
        right after :meth:`async_identify_wallboxes` and before the entity
        platforms are set up.
        """
        if not self._wallboxes:
            return
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_wallbox_phase_data, self._wallboxes[0]["index"]
            )
        except HomeAssistantError as ex:
            _LOGGER.debug("Wallbox per-phase metering not supported: %s", ex)
            self._capabilities["wallbox_phases"] = False
            return

        # Supported only if the device answers with numeric counters. Error
        # placeholders are returned as strings and therefore rejected.
        self._capabilities["wallbox_phases"] = any(
            isinstance(data.get(key), (int, float)) and not isinstance(data.get(key), bool)
            for key in (
                "power_l1",
                "power_l2",
                "power_l3",
                "energy_l1",
                "energy_l2",
                "energy_l3",
            )
        )
        _LOGGER.debug(
            "Wallbox per-phase metering supported: %s",
            self._capabilities["wallbox_phases"],
        )

    @property
    def capabilities(self) -> dict[str, bool]:
        """Return the detected capability flags."""
        return self._capabilities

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

        if self._update_guard_wallboxsettings is False:
            if self.wallboxes:
                _LOGGER.debug("Polling wallbox")
                await self._load_and_process_wallbox_data()
            else:
                _LOGGER.debug("Skipping wallbox poll, no wallboxes configured")
        else:
            _LOGGER.debug("Not polling wallbox, they are updating right now")

        if self.create_battery_devices:
            _LOGGER.debug("Polling battery data")
            await self.battery_manager.async_load_and_process_battery_data()

        _LOGGER.debug("Polling DCDC converter data")
        await self._load_and_process_dcdc_data()

        _LOGGER.debug("Polling PVI extended data")
        await self._load_and_process_pvi_extended()

        _LOGGER.debug("Polling system info extended data")
        await self._load_and_process_system_info_extended()

        _LOGGER.debug("Polling battery extended data")
        await self._load_and_process_battery_extended()

        _LOGGER.debug("Polling remaining battery power")
        await self._load_and_process_remaining_battery_power()

        _LOGGER.debug("Polling EMS limits data")
        await self._load_and_process_ems_limits()

        _LOGGER.debug("Polling generator state")
        await self._load_and_process_generator_state()

        _LOGGER.debug("Polling EMS extended settings")
        await self._load_and_process_ems_extended()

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
            _LOGGER.warning("Failed to load DCDC data, not updating data: %s", ex)
            return

        self._mydata["dcdc-state"] = request_data.get("state")
        self._mydata["dcdc-substate"] = request_data.get("substate")
        self._mydata["dcdc-u-bat"] = request_data.get("u_bat")
        self._mydata["dcdc-u-dcl"] = request_data.get("u_dcl")
        self._mydata["dcdc-i-bat"] = request_data.get("i_bat")
        self._mydata["dcdc-i-dcl"] = request_data.get("i_dcl")
        self._mydata["dcdc-p-bat"] = request_data.get("p_bat")
        self._mydata["dcdc-p-dcl"] = request_data.get("p_dcl")

    async def _load_and_process_pvi_extended(self) -> None:
        """Load PVI on-grid status, last error, apparent/reactive power."""
        if self._isFarmController:
            return
        try:
            on_grid_data = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_on_grid
            )
            power_data = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_apparent_reactive_power
            )
            energy_data = await self.hass.async_add_executor_job(
                self.proxy.get_pvi_ac_energy_all
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load PVI extended data: %s", ex)
            return

        self._mydata["pvi-on-grid"] = on_grid_data.get("on_grid")
        raw_error = on_grid_data.get("last_error")
        state, attrs = self._decode_pvi_error(raw_error)
        self._mydata["pvi-last-error"] = state
        if attrs:
            self._mydata["pvi-last-error-attributes"] = attrs
        for key, value in power_data.items():
            self._mydata[f"pvi-{key}"] = value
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
        match = re.match(
            r"^\s*(\d+)\s*\[\s*(?:0x)?([0-9A-Fa-f]+)\s*\]", raw
        )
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

    async def _load_and_process_system_info_extended(self) -> None:
        """Load filesystem usage, network info, server status, update status."""
        try:
            fs_data = await self.hass.async_add_executor_job(self.proxy.get_fs_usage)
            network_data = await self.hass.async_add_executor_job(
                self.proxy.get_network_info
            )
            server_data = await self.hass.async_add_executor_job(
                self.proxy.get_server_online_status
            )
            update_status = await self.hass.async_add_executor_job(
                self.proxy.get_update_status
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load system info extended: %s", ex)
            return

        for key, value in fs_data.items():
            self._mydata[f"sys-{key}"] = value
        self._mydata["sys-ip-address"] = network_data.get("ip_address")
        self._mydata["sys-subnet-mask"] = network_data.get("subnet_mask")
        self._mydata["sys-gateway"] = network_data.get("gateway")
        self._mydata["sys-dns"] = network_data.get("dns")
        self._mydata["sys-dhcp-status"] = network_data.get("dhcp_status")
        self._mydata["sys-server-online"] = server_data.get("server_online")
        self._mydata["sys-system-rebooting"] = server_data.get("system_rebooting")
        self._mydata["sys-update-status"] = update_status

    async def _load_and_process_battery_extended(self) -> None:
        """Load battery cell voltage range, BPM status and internals."""
        try:
            cell_data = await self.hass.async_add_executor_job(
                self.proxy.get_battery_cell_voltage_range
            )
            internals = await self.hass.async_add_executor_job(
                self.proxy.get_battery_internals
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load battery extended data: %s", ex)
            return

        self._mydata["bat-max-cell-voltage"] = cell_data.get("max_cell_voltage")
        self._mydata["bat-min-cell-voltage"] = cell_data.get("min_cell_voltage")
        self._mydata["bat-bpm-status"] = internals.get("bpm_status")

    async def _load_and_process_remaining_battery_power(self) -> None:
        """Load remaining battery charge/discharge power."""
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_remaining_battery_power
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load remaining battery power: %s", ex)
            return

        self._mydata["ems-remaining-charge-power"] = data.get("remaining_charge_power")
        self._mydata["ems-remaining-discharge-power"] = data.get("remaining_discharge_power")

    async def _load_and_process_ems_limits(self) -> None:
        """Load used charge/discharge limits."""
        try:
            data = await self.hass.async_add_executor_job(
                self.proxy.get_used_charge_discharge_limits
            )
        except HomeAssistantError as ex:
            _LOGGER.warning("Failed to load EMS limits: %s", ex)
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
            _LOGGER.debug("Failed to load generator state: %s", ex)
            return

        self._mydata["ems-generator-state"] = bool(data.get("generator_state"))

    async def _load_and_process_ems_extended(self) -> None:
        """Load EMS settings: EP reserve, peak shaving, regulator mode, EP delay, etc."""
        if self.has_capability("ep_reserve"):
            try:
                ep_reserve = await self.hass.async_add_executor_job(self.proxy.get_ep_reserve)
                self._mydata["ems-ep-reserve"] = ep_reserve
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load EP reserve: %s", ex)
        if self.has_capability("peak_shaving"):
            try:
                peak_power = await self.hass.async_add_executor_job(self.proxy.get_peak_shaving_power)
                self._mydata["ems-peak-shaving-power"] = peak_power
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load peak shaving power: %s", ex)
        if self.has_capability("regulator"):
            try:
                reg_mode = await self.hass.async_add_executor_job(self.proxy.get_regulator_mode)
                self._mydata["ems-regulator-mode"] = str(reg_mode) if reg_mode is not None else None
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load regulator mode: %s", ex)
            try:
                reg_strategy = await self.hass.async_add_executor_job(self.proxy.get_regulator_strategy)
                self._mydata["ems-regulator-strategy"] = str(reg_strategy) if reg_strategy is not None else None
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load regulator strategy: %s", ex)
        if self.has_capability("generator"):
            try:
                gen_mode = await self.hass.async_add_executor_job(self.proxy.get_generator_mode)
                self._mydata["ems-generator-mode"] = str(gen_mode) if gen_mode is not None else None
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load generator mode: %s", ex)
        if self.has_capability("ep_delay"):
            try:
                ep_delay = await self.hass.async_add_executor_job(self.proxy.get_ep_delay)
                self._mydata["ems-ep-delay"] = ep_delay
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load EP delay: %s", ex)
        if self.has_capability("max_fuse_power"):
            try:
                max_fuse = await self.hass.async_add_executor_job(self.proxy.get_max_fuse_power)
                self._mydata["ems-max-fuse-power"] = max_fuse
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load max fuse power: %s", ex)
        if self.has_capability("connected_power"):
            try:
                connected = await self.hass.async_add_executor_job(self.proxy.get_connected_power)
                self._mydata["ems-connected-power"] = connected
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load connected power: %s", ex)
        try:
            ep_overload = await self.hass.async_add_executor_job(self.proxy.get_emergency_power_overload_status)
            self._mydata["ems-ep-overload"] = bool(ep_overload) if ep_overload is not None else None
        except HomeAssistantError as ex:
            _LOGGER.debug("Failed to load EP overload status: %s", ex)

        # Switch state read-back so the entities do not stay "unknown".
        try:
            balanced = await self.hass.async_add_executor_job(
                self.proxy.get_balanced_phases
            )
            if balanced is not None:
                self._mydata["ems-balanced-phases"] = bool(balanced)
        except HomeAssistantError as ex:
            _LOGGER.debug("Failed to load balanced phases: %s", ex)
        try:
            buzzer = await self.hass.async_add_executor_job(
                self.proxy.get_error_buzzer_enabled
            )
            if buzzer is not None:
                self._mydata["ems-error-buzzer"] = bool(buzzer)
        except HomeAssistantError as ex:
            _LOGGER.debug("Failed to load error buzzer state: %s", ex)
        try:
            training = await self.hass.async_add_executor_job(
                self.proxy.get_battery_training_mode
            )
            if training is not None:
                self._mydata["bat-training-mode"] = bool(training)
        except HomeAssistantError as ex:
            _LOGGER.debug("Failed to load battery training mode: %s", ex)
        if self.has_capability("ep_wallbox"):
            try:
                allow = await self.hass.async_add_executor_job(
                    self.proxy.get_ep_wallbox_allow
                )
                if allow is not None:
                    self._mydata["ems-ep-wallbox-allow"] = bool(allow)
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load EP wallbox allow: %s", ex)
        if not self._isFarmController:
            try:
                silence = await self.hass.async_add_executor_job(
                    self.proxy.get_pvi_device_silence
                )
                if silence is not None:
                    self._mydata["pvi-device-silence"] = bool(silence)
            except HomeAssistantError as ex:
                _LOGGER.debug("Failed to load PVI device silence: %s", ex)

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

    async def _load_and_process_wallbox_data(self) -> None:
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

            # Also load wallbox diagnostics (temperatures, error/warning flags)
            try:
                diag_data: dict[str, Any] = await self.hass.async_add_executor_job(
                    self.proxy.get_wallbox_diagnostics, wallbox["index"]
                )
                self._mydata[f"{wallbox_key}-diag-errors"] = diag_data.get("diag_errors")
                self._mydata[f"{wallbox_key}-diag-warnings"] = diag_data.get("diag_warnings")
                self._mydata[f"{wallbox_key}-diag-temp-1"] = diag_data.get("diag_temp_1")
                self._mydata[f"{wallbox_key}-diag-temp-2"] = diag_data.get("diag_temp_2")
            except HomeAssistantError as ex:
                _LOGGER.debug(
                    "Failed to load wallbox %s diagnostics: %s",
                    wallbox["index"],
                    ex,
                )

            # Per-phase metering (only when the device supports it)
            if self.has_capability("wallbox_phases"):
                try:
                    phase_data: dict[str, Any] = (
                        await self.hass.async_add_executor_job(
                            self.proxy.get_wallbox_phase_data, wallbox["index"]
                        )
                    )
                    for key, value in phase_data.items():
                        self._mydata[
                            f"{wallbox_key}-{key.replace('_', '-')}"
                        ] = value
                except HomeAssistantError as ex:
                    _LOGGER.debug(
                        "Failed to load wallbox %s phase data: %s",
                        wallbox["index"],
                        ex,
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
        """Get the local start-of-day timestamp for DB Query, needs some tweaking."""
        today: datetime = start_of_local_day()
        today_ts: int = int(as_timestamp(today))
        _LOGGER.debug(
            "Midnight is %s, DB query timestamp is %s, applied offset: %s",
            today,
            today_ts,
            self._timezone_offset,
        )
        # tz_hass: pytz.timezone = pytz.timezone("Europe/Berlin")
        # today: datetime = datetime.now(tz_hass).replace(hour=0, minute=0, second=0, microsecond=0)
        # today_ts: int = today.timestamp()
        # Move to local time, the Timestamp needed by the E3DC DB queries are
        # not in UTC as they should be.
        today_ts += self._timezone_offset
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

    async def async_start_emergency_power_test(self) -> bool:
        """Start an emergency power test."""
        _LOGGER.debug("Starting emergency power test")
        try:
            await self.hass.async_add_executor_job(
                self.proxy.start_emergency_power_test
            )
            _LOGGER.debug("Emergency power test started")
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to start emergency power test: %s", ex)
            return False

    async def async_confirm_errors(self) -> bool:
        """Confirm/acknowledge all current errors."""
        _LOGGER.debug("Confirming all errors")
        try:
            await self.hass.async_add_executor_job(
                self.proxy.confirm_errors
            )
            _LOGGER.debug("Errors confirmed")
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to confirm errors: %s", ex)
            return False

    async def async_system_reboot(self) -> bool:
        """Request a system reboot."""
        _LOGGER.debug("Requesting system reboot")
        try:
            await self.hass.async_add_executor_job(
                self.proxy.system_reboot
            )
            _LOGGER.debug("System reboot requested")
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to request system reboot: %s", ex)
            return False

    async def async_abort_wallbox_charging(self, wallbox_index: int) -> bool:
        """Abort a wallbox charging session."""
        _LOGGER.debug("Aborting wallbox %s charging", wallbox_index)
        try:
            await self.hass.async_add_executor_job(
                self.proxy.abort_wallbox_charging, wallbox_index
            )
            _LOGGER.debug("Wallbox %s charging aborted", wallbox_index)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to abort wallbox charging: %s", ex)
            return False

    async def async_set_emergency_power(self, enabled: bool) -> bool:
        """Enable or disable emergency power mode."""
        _LOGGER.debug("Setting emergency power to %s", enabled)
        try:
            await self.hass.async_add_executor_job(
                self.proxy.set_emergency_power, enabled
            )
            _LOGGER.debug("Emergency power set to %s", enabled)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set emergency power: %s", ex)
            return False

    async def async_set_ep_wallbox_allow(self, allow: bool) -> bool:
        """Set whether wallbox is allowed during emergency power."""
        _LOGGER.debug("Setting EP wallbox allow to %s", allow)
        try:
            await self.hass.async_add_executor_job(
                self.proxy.set_ep_wallbox_allow, allow
            )
            self._mydata["ems-ep-wallbox-allow"] = allow
            _LOGGER.debug("EP wallbox allow set to %s", allow)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set EP wallbox allow: %s", ex)
            return False

    # ── Select controls ────────────────────────────────────────────

    async def async_set_regulator_mode(self, mode: int) -> bool:
        """Set the regulator mode."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_regulator_mode, mode)
            self._mydata["ems-regulator-mode"] = str(mode)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set regulator mode: %s", ex)
            return False

    async def async_set_regulator_strategy(self, strategy: int) -> bool:
        """Set the regulator strategy."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_regulator_strategy, strategy)
            self._mydata["ems-regulator-strategy"] = str(strategy)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set regulator strategy: %s", ex)
            return False

    async def async_set_generator_mode(self, mode: int) -> bool:
        """Set the generator mode."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_generator_mode, mode)
            self._mydata["ems-generator-mode"] = str(mode)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set generator mode: %s", ex)
            return False

    # ── Extended controls ───────────────────────────────────────────

    async def async_set_balanced_phases(self, enabled: bool) -> bool:
        """Enable or disable balanced phases."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_balanced_phases, enabled)
            self._mydata["ems-balanced-phases"] = enabled
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set balanced phases: %s", ex)
            return False

    async def async_set_error_buzzer(self, enabled: bool) -> bool:
        """Enable or disable the error buzzer."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_error_buzzer_enabled, enabled)
            self._mydata["ems-error-buzzer"] = enabled
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set error buzzer: %s", ex)
            return False

    async def async_set_pvi_device_silence(self, silent: bool) -> bool:
        """Enable or disable PVI device silence."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_pvi_device_silence, silent)
            self._mydata["pvi-device-silence"] = silent
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set PVI device silence: %s", ex)
            return False

    async def async_set_battery_training_mode(self, enabled: bool) -> bool:
        """Enable or disable battery training mode."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_battery_training_mode, enabled)
            self._mydata["bat-training-mode"] = enabled
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set battery training mode: %s", ex)
            return False

    async def async_set_dcdc_idle(self) -> bool:
        """Set the DC-DC converter to idle."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_dcdc_idle)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set DCDC to idle: %s", ex)
            return False

    async def async_set_wallbox_auto_phase_switch(self, enabled: bool, wallbox_index: int) -> bool:
        """Enable or disable auto phase switching for wallbox."""
        try:
            await self.hass.async_add_executor_job(
                self.proxy.set_wallbox_auto_phase_switch, enabled, wallbox_index
            )
            for wb in self._wallboxes:
                if wb["index"] == wallbox_index:
                    self._mydata[f"{wb['key']}-auto-phase-switch"] = enabled
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set wallbox auto phase switch: %s", ex)
            return False

    async def async_wallbox_charge_full(self, wallbox_index: int) -> bool:
        """Force wallbox to charge until full."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_wallbox_charge_full, wallbox_index)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set wallbox charge full: %s", ex)
            return False

    async def async_pvi_self_test(self) -> bool:
        """Start PVI self test."""
        try:
            await self.hass.async_add_executor_job(self.proxy.pvi_self_test)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to start PVI self-test: %s", ex)
            return False

    async def async_discharge_until_empty(self) -> bool:
        """Force battery discharge until empty."""
        try:
            await self.hass.async_add_executor_job(self.proxy.discharge_until_empty)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to start discharge until empty: %s", ex)
            return False

    async def async_restart_application(self) -> bool:
        """Restart the E3DC application."""
        try:
            await self.hass.async_add_executor_job(self.proxy.restart_application)
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to restart application: %s", ex)
            return False

    async def async_set_derate_percent(self, percent: float) -> bool:
        """Set the overall derating percentage."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_derate_percent, percent)
            self._mydata["ems-derate-percent"] = percent
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set derate percent: %s", ex)
            return False

    async def async_set_ep_delay(self, delay: int) -> bool:
        """Set the emergency power delay."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_ep_delay, delay)
            self._mydata["ems-ep-delay"] = delay
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set EP delay: %s", ex)
            return False

    async def async_set_pvi_derate_to_power(self, power: int) -> bool:
        """Derate the PVI to a specific power limit."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_pvi_derate_to_power, power)
            self._mydata["pvi-derate-to-power"] = power
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to derate PVI: %s", ex)
            return False

    async def async_set_ep_reserve(self, reserve_w: int) -> bool:
        """Set the emergency power reserve."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_ep_reserve, reserve_w)
            self._mydata["ems-ep-reserve"] = reserve_w
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set EP reserve: %s", ex)
            return False

    async def async_set_peak_shaving_power(self, power: int) -> bool:
        """Set peak shaving power."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_peak_shaving_power, power)
            self._mydata["ems-peak-shaving-power"] = power
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set peak shaving power: %s", ex)
            return False

    async def async_set_max_fuse_power(self, power: int) -> bool:
        """Set maximum fuse power."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_max_fuse_power, power)
            self._mydata["ems-max-fuse-power"] = power
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set max fuse power: %s", ex)
            return False

    async def async_set_connected_power(self, power: int) -> bool:
        """Set connected power."""
        try:
            await self.hass.async_add_executor_job(self.proxy.set_connected_power, power)
            self._mydata["ems-connected-power"] = power
            return True
        except HomeAssistantError as ex:
            _LOGGER.error("Failed to set connected power: %s", ex)
            return False

    def is_farm_controller(self) -> bool:
        """Return whether the device is a farm controller."""
        return self._isFarmController
