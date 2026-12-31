"""E3DC Switch platform."""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
import logging
from typing import Any, Final

from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class E3DCSwitchEntityDescription(SwitchEntityDescription):
    """Derived helper for advanced configs."""

    on_icon: str | None = None
    off_icon: str | None = None
    enabling_depends_on_wallbox: bool = False
    available_fn: Callable[[E3DCCoordinator], bool] | None = None
    async_turn_on_action: (
        Callable[[E3DCCoordinator], Coroutine[Any, Any, Any]] | None
    ) = None
    async_turn_off_action: (
        Callable[[E3DCCoordinator], Coroutine[Any, Any, Any]] | None
    ) = None


# Maps optional capabilities to the switch keys they gate.
_SWITCH_CAPABILITY_KEYS: dict[str, str] = {
    "ems-ep-wallbox-allow": "ep_wallbox",
    "ems-error-buzzer": "error_buzzer",
    "pvi-device-silence": "pvi_device_silence",
    "bat-training-mode": "battery_training",
}


SWITCHES: Final[tuple[E3DCSwitchEntityDescription, ...]] = (
    # CONFIG AND DIAGNOSTIC SWITCHES
    E3DCSwitchEntityDescription(
        key="pset-powersaving-enabled",
        translation_key="pset-powersaving-enabled",
        on_icon="mdi:leaf",
        off_icon="mdi:leaf-off",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        async_turn_on_action=lambda coordinator: coordinator.async_set_powersave(True),
        async_turn_off_action=lambda coordinator: coordinator.async_set_powersave(
            False
        ),
    ),
    E3DCSwitchEntityDescription(
        key="pset-weatherregulationenabled",
        translation_key="pset-weatherregulationenabled",
        on_icon="mdi:weather-sunny",
        off_icon="mdi:weather-sunny-off",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_weather_regulated_charge(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_weather_regulated_charge(False)
        ),
    ),
    # EMS WALLBOX SWITCHES
    E3DCSwitchEntityDescription(
        key="battery-before-car-mode",
        translation_key="battery-before-car-mode",
        on_icon="mdi:battery-check",
        off_icon="mdi:car-electric",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        enabling_depends_on_wallbox=True,
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_battery_before_car_mode(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_battery_before_car_mode(False)
        ),
    ),
    E3DCSwitchEntityDescription(
        key="battery-to-car-mode",
        translation_key="battery-to-car-mode",
        on_icon="mdi:battery-lock-open",
        off_icon="mdi:battery-lock",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        enabling_depends_on_wallbox=True,
        available_fn=lambda coordinator: (
            not coordinator.data.get("battery-before-car-mode")
        ),
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_battery_to_car_mode(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_battery_to_car_mode(False)
        ),
    ),
    E3DCSwitchEntityDescription(
        key="wallbox-enforce-power-assignment",
        translation_key="wallbox-enforce-power-assignment",
        on_icon="mdi:battery-lock",
        off_icon="mdi:battery-lock-open",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        enabling_depends_on_wallbox=True,
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_wallbox_enforce_power_assignment(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_wallbox_enforce_power_assignment(False)
        ),
    ),
    # ── System config switches ─────────────────────────────────────────
    E3DCSwitchEntityDescription(
        key="ems-ep-wallbox-allow",
        translation_key="ems-ep-wallbox-allow",
        on_icon="mdi:ev-station",
        off_icon="mdi:ev-station-off",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        enabling_depends_on_wallbox=True,
        async_turn_on_action=lambda coordinator: coordinator.async_set_ep_wallbox_allow(
            True
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_ep_wallbox_allow(False)
        ),
    ),
    E3DCSwitchEntityDescription(
        key="ems-error-buzzer",
        translation_key="ems-error-buzzer",
        on_icon="mdi:volume-high",
        off_icon="mdi:volume-off",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        async_turn_on_action=lambda coordinator: coordinator.async_set_error_buzzer(
            True
        ),
        async_turn_off_action=lambda coordinator: coordinator.async_set_error_buzzer(
            False
        ),
    ),
    E3DCSwitchEntityDescription(
        key="pvi-device-silence",
        translation_key="pvi-device-silence",
        on_icon="mdi:volume-off",
        off_icon="mdi:volume-high",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_pvi_device_silence(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_pvi_device_silence(False)
        ),
    ),
    E3DCSwitchEntityDescription(
        key="bat-training-mode",
        translation_key="bat-training-mode",
        on_icon="mdi:account-school",
        off_icon="mdi:account-school-outline",
        device_class=SwitchDeviceClass.SWITCH,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        async_turn_on_action=lambda coordinator: (
            coordinator.async_set_battery_training_mode(True)
        ),
        async_turn_off_action=lambda coordinator: (
            coordinator.async_set_battery_training_mode(False)
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize Switch Platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]
    entities: list[E3DCSwitch] = []
    wallboxes_present = len(coordinator.wallboxes) > 0
    for description in SWITCHES:
        capability = _SWITCH_CAPABILITY_KEYS.get(description.key)
        if capability is not None and not coordinator.has_capability(capability):
            continue
        # If enabling_depends_on_wallbox, set entity_registry_enabled_default accordingly
        if getattr(description, "enabling_depends_on_wallbox", False):
            # Create a new instance with the correct flag
            desc = replace(
                description, entity_registry_enabled_default=wallboxes_present
            )
            entities.append(E3DCSwitch(coordinator, desc, entry.unique_id))
        else:
            entities.append(E3DCSwitch(coordinator, description, entry.unique_id))

    for wallbox in coordinator.wallboxes:
        # Get the UID & Key for the given wallbox
        unique_id = wallbox["key"]
        wallbox_key = wallbox["key"]

        wallbox_sun_mode_description = E3DCSwitchEntityDescription(
            # TODO: Figure out how the icons match the on/off state
            key=f"{wallbox_key}-sun-mode",
            translation_key="wallbox-sun-mode",
            name="Wallbox Sun Mode",
            on_icon="mdi:weather-sunny",
            off_icon="mdi:weather-sunny-off",
            device_class=SwitchDeviceClass.SWITCH,
            async_turn_on_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_set_wallbox_sun_mode(True, index)
            ),
            async_turn_off_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_set_wallbox_sun_mode(False, index)
            ),
        )
        entities.append(
            E3DCSwitch(
                coordinator,
                wallbox_sun_mode_description,
                unique_id,
                wallbox["deviceInfo"],
            )
        )

        wallbox_schuko_description = E3DCSwitchEntityDescription(
            key=f"{wallbox_key}-schuko",
            translation_key="wallbox-schuko",
            name="Wallbox Schuko",
            on_icon="mdi:power-plug",
            off_icon="mdi:power-plug-off",
            device_class=SwitchDeviceClass.OUTLET,
            async_turn_on_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_set_wallbox_schuko(True, index)
            ),
            async_turn_off_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_set_wallbox_schuko(False, index)
            ),
            entity_registry_enabled_default=False,  # Disabled per default as only Wallbox multi connect I provides this feature
        )
        entities.append(
            E3DCSwitch(
                coordinator,
                wallbox_schuko_description,
                unique_id,
                wallbox["deviceInfo"],
            )
        )

        if coordinator.has_wallbox_capability(wallbox["index"], "wallbox_auto_phase"):
            wallbox_auto_phase_description = E3DCSwitchEntityDescription(
                key=f"{wallbox_key}-auto-phase-switch",
                translation_key="wallbox-auto-phase-switch",
                on_icon="mdi:swap-horizontal-bold",
                off_icon="mdi:swap-horizontal",
                device_class=SwitchDeviceClass.SWITCH,
                entity_category=EntityCategory.CONFIG,
                entity_registry_enabled_default=False,
                async_turn_on_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_auto_phase_switch(True, index)
                ),
                async_turn_off_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_auto_phase_switch(False, index)
                ),
            )
            entities.append(
                E3DCSwitch(
                    coordinator,
                    wallbox_auto_phase_description,
                    unique_id,
                    wallbox["deviceInfo"],
                )
            )

        if coordinator.has_wallbox_capability(wallbox["index"], "wallbox_rfid"):
            wallbox_charge_authorization_description = E3DCSwitchEntityDescription(
                key=f"{wallbox_key}-charge-authorization",
                translation_key="wallbox-charge-authorization",
                on_icon="mdi:card-account-details",
                off_icon="mdi:card-account-details-outline",
                device_class=SwitchDeviceClass.SWITCH,
                entity_category=EntityCategory.CONFIG,
                entity_registry_enabled_default=False,
                async_turn_on_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_auth_required(True, index)
                ),
                async_turn_off_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_auth_required(False, index)
                ),
            )
            entities.append(
                E3DCSwitch(
                    coordinator,
                    wallbox_charge_authorization_description,
                    unique_id,
                    wallbox["deviceInfo"],
                )
            )

            wallbox_rfid_reader_description = E3DCSwitchEntityDescription(
                key=f"{wallbox_key}-rfid-reader",
                translation_key="wallbox-rfid-reader",
                on_icon="mdi:nfc",
                off_icon="mdi:nfc-off",
                device_class=SwitchDeviceClass.SWITCH,
                entity_category=EntityCategory.CONFIG,
                entity_registry_enabled_default=False,
                async_turn_on_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_rfid_reader_enabled(True, index)
                ),
                async_turn_off_action=lambda coordinator, index=wallbox["index"]: (
                    coordinator.async_set_wallbox_rfid_reader_enabled(False, index)
                ),
            )
            entities.append(
                E3DCSwitch(
                    coordinator,
                    wallbox_rfid_reader_description,
                    unique_id,
                    wallbox["deviceInfo"],
                )
            )

    async_add_entities(entities)


class E3DCSwitch(CoordinatorEntity, SwitchEntity):
    """Custom E3DC Switch Implementation."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: E3DCCoordinator,
        description: E3DCSwitchEntityDescription,
        uid: str,
        device_info: DeviceInfo | None = None,
    ) -> None:
        """Initialize the Switch."""
        super().__init__(coordinator)
        self.coordinator: E3DCCoordinator = coordinator
        self.entity_description: E3DCSwitchEntityDescription = description
        self._attr_is_on = self.coordinator.data.get(self.entity_description.key)
        self._attr_unique_id = f"{uid}_{description.key}"
        self._has_custom_icons: bool = (
            self.entity_description.on_icon is not None
            and self.entity_description.off_icon is not None
        )
        if device_info is not None:
            self._deviceInfo = device_info
        else:
            self._deviceInfo = self.coordinator.device_info()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return super().available and (
            self.entity_description.available_fn(self.coordinator)
            if self.entity_description.available_fn is not None
            else True
        )

    @property
    def icon(self) -> str | None:
        """Return dynamic icon reference."""
        if self._has_custom_icons:
            return (
                self.entity_description.on_icon
                if (self.is_on)
                else self.entity_description.off_icon
            )

        return self._attr_icon

    @callback
    def _handle_coordinator_update(self) -> None:
        """Process coordinator updates."""
        self._attr_is_on = self.coordinator.data.get(self.entity_description.key)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the switch after the write succeeded."""
        action = self.entity_description.async_turn_on_action
        if action is None:
            return
        result = await action(self.coordinator)
        if result is False:
            raise HomeAssistantError(f"Failed to turn on {self.entity_description.key}")
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the switch after the write succeeded."""
        action = self.entity_description.async_turn_off_action
        if action is None:
            return
        result = await action(self.coordinator)
        if result is False:
            raise HomeAssistantError(
                f"Failed to turn off {self.entity_description.key}"
            )
        self._attr_is_on = False
        self.async_write_ha_state()

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return self._deviceInfo
