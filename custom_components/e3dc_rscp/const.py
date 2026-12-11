"""Constants for the E3DC Remote Storage Control Protocol integration."""

from enum import Enum
from typing import cast

from homeassistant.const import Platform

CONF_RSCPKEY = "rscpkey"
CONF_FARMCONTROLLER = "farmcontroller"
CONF_VERSION = 2
CONF_AUTH_TYPE = "auth_type"
AUTH_TYPE_CLOUD = "cloud"
AUTH_TYPE_LOCAL = "local"
LOCAL_USERNAME = "local.user"
DOMAIN = "e3dc_rscp"
ERROR_AUTH_INVALID = "invalid_auth"
ERROR_CANNOT_CONNECT = "cannot_connect"
CONF_CREATE_BATTERY_DEVICES = "create_battery_devices"
DEFAULT_CREATE_BATTERY_DEVICES = False
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 10
MIN_SCAN_INTERVAL = 5
MAX_SCAN_INTERVAL = 60

# Battery module sensors (all are raw sensors with data_key)
BATTERY_MODULE_RAW_SENSORS: tuple[tuple[str, str], ...] = (
    ("current", "current"),
    ("currentAvg30s", "current-avg-30s"),
    ("cycleCount", "cycle-count"),
    ("designCapacity", "design-capacity"),
    ("designVoltage", "design-voltage"),
    ("endOfDischarge", "end-of-discharge"),
    ("error", "error"),
    ("fullChargeCapacity", "full-charge-capacity"),
    ("maxChargeCurrent", "max-charge-current"),
    ("maxChargeTemperature", "max-charge-temperature"),
    ("maxChargeVoltage", "max-charge-voltage"),
    ("maxDischargeCurrent", "max-discharge-current"),
    ("minChargeTemperature", "min-charge-temperature"),
    ("parallelCellCount", "parallel-cell-count"),
    ("sensorCount", "sensor-count"),
    ("seriesCellCount", "series-cell-count"),
    ("remainingCapacity", "remaining-capacity"),
    ("soc", "soc"),
    ("soh", "soh-reported"),  # Device-reported SoH (may be inaccurate)
    ("status", "status"),
    ("voltage", "voltage"),
    ("voltageAvg30s", "voltage-avg-30s"),
    ("warning", "warning"),
    ("manufactureDate", "manufacture-date"),
)

# Battery module calculated sensors (slug only)
BATTERY_MODULE_CALCULATED_SENSORS: tuple[str, ...] = (
    "soh",  # Calculated SoH (always calculated from capacities)
)

# Battery pack raw sensors (data_key, slug)
BATTERY_PACK_RAW_SENSORS: tuple[tuple[str, str], ...] = (
    ("asoc", "asoc"),
    ("chargeCycles", "charge-cycles"),
    ("current", "current"),
    ("designCapacity", "design-capacity"),
    ("deviceConnected", "device-connected"),
    ("deviceInService", "device-in-service"),
    ("deviceWorking", "device-working"),
    ("eodVoltage", "eod-voltage"),
    ("errorCode", "error-code"),
    ("fcc", "full-charge-capacity"),
    ("maxBatVoltage", "max-battery-voltage"),
    ("maxChargeCurrent", "max-charge-current"),
    ("maxDischargeCurrent", "max-discharge-current"),
    ("maxDcbCellTemp", "max-dcb-cell-temperature"),
    ("minDcbCellTemp", "min-dcb-cell-temperature"),
    ("moduleVoltage", "module-voltage"),
    ("rc", "remaining-capacity"),
    ("readyForShutdown", "ready-for-shutdown"),
    ("rsoc", "rsoc"),
    ("rsocReal", "rsoc-real"),
    ("statusCode", "status-code"),
    ("terminalVoltage", "terminal-voltage"),
    ("totalUseTime", "total-use-time"),
    ("totalDischargeTime", "total-discharge-time"),
    ("trainingMode", "training-mode"),
    ("usuableCapacity", "usable-capacity"),
    ("usuableRemainingCapacity", "usable-remaining-capacity"),
)

# Battery pack calculated sensors (slug only, calculated in _calculate_battery_pack_value)
BATTERY_PACK_CALCULATED_SENSORS: tuple[str, ...] = (
    "design-energy",
    "full-energy",
    "remaining-energy",
    "usable-remaining-energy",
    "state-of-health",
)

SERVICE_CLEAR_POWER_LIMITS = "clear_power_limits"
SERVICE_SET_POWER_LIMITS = "set_power_limits"
SERVICE_MANUAL_CHARGE = "manual_charge"
SERVICE_SET_WALLBOX_MAX_CHARGE_CURRENT = "set_wallbox_max_charge_current"
SERVICE_SET_POWER_MODE = "set_power_mode"
MAX_WALLBOXES_POSSIBLE = 8  # 8 is the maximum according to RSCP Specification

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
]

SERVICE_SET_IDLE_PERIODS = "set_idle_periods"
SERVICE_CLEAR_IDLE_PERIODS = "clear_idle_periods"


class PowerMode(Enum):
    """Enum for power modes in E3DC RSCP."""

    IDLE = "0"
    DISCHARGE = "1"
    CHARGE = "2"

    @classmethod
    def has_value(self, value) -> bool:
        """Check if a value is a valid PowerMode."""
        return value in self._value2member_map_

    @classmethod
    def get_enum(self, value) -> "PowerMode | None":
        """Get the PowerMode member by value."""
        return cast("PowerMode | None", self._value2member_map_.get(value, None))


class SetPowerMode(Enum):
    """Enum for set power modes in E3DC RSCP."""

    NORMAL = "0"
    IDLE = "1"
    DISCHARGE = "2"
    CHARGE = "3"
    CHARGE_GRID = "4"

    @classmethod
    def has_value(self, value) -> bool:
        """Check if a value is a valid SetPowerMode."""
        return value in self._value2member_map_

    @classmethod
    def get_enum(self, value) -> "SetPowerMode | None":
        """Get the SetPowerMode member by value."""
        return cast("SetPowerMode | None", self._value2member_map_.get(value, None))


class EntryType(Enum):
    """Entry types for E3DC sensors to distinguish between farm controller, members or both (ununsed atm)."""

    FARM = "farm"
    MEMBER = "member"
    BOTH = "both"
