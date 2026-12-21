"""E3DC Button platform."""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
import logging
from typing import Any, Final

from homeassistant.components.button import (
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class E3DCButtonEntityDescription(ButtonEntityDescription):
    """Derived helper for advanced configs."""

    icon: str | None = None
    async_press_action: Callable[[E3DCCoordinator], Coroutine[Any, Any, Any]] | None = (
        None
    )


BUTTONS: Final[tuple[E3DCButtonEntityDescription, ...]] = (
    E3DCButtonEntityDescription(
        key="start-emergency-power-test",
        translation_key="start-emergency-power-test",
        icon="mdi:home-lightning-bolt",
        async_press_action=lambda coordinator: (
            coordinator.async_start_emergency_power_test()
        ),
    ),
    E3DCButtonEntityDescription(
        key="confirm-errors",
        translation_key="confirm-errors",
        icon="mdi:check-circle",
        async_press_action=lambda coordinator: coordinator.async_confirm_errors(),
    ),
    E3DCButtonEntityDescription(
        key="restart-application",
        translation_key="restart-application",
        icon="mdi:reload",
        entity_registry_enabled_default=False,
        async_press_action=lambda coordinator: coordinator.async_restart_application(),
    ),
    E3DCButtonEntityDescription(
        key="system-reboot",
        translation_key="system-reboot",
        icon="mdi:restart",
        entity_registry_enabled_default=False,
        async_press_action=lambda coordinator: coordinator.async_system_reboot(),
    ),
    E3DCButtonEntityDescription(
        key="pvi-self-test",
        translation_key="pvi-self-test",
        icon="mdi:wrench",
        entity_registry_enabled_default=False,
        async_press_action=lambda coordinator: coordinator.async_pvi_self_test(),
    ),
    E3DCButtonEntityDescription(
        key="discharge-until-empty",
        translation_key="discharge-until-empty",
        icon="mdi:battery-minus",
        entity_registry_enabled_default=False,
        async_press_action=lambda coordinator: (
            coordinator.async_discharge_until_empty()
        ),
    ),
    E3DCButtonEntityDescription(
        key="dcdc-idle",
        translation_key="dcdc-idle",
        icon="mdi:current-dc",
        entity_registry_enabled_default=False,
        async_press_action=lambda coordinator: coordinator.async_set_dcdc_idle(),
    ),
)

_BUTTON_CAPABILITY_KEYS: dict[str, str] = {
    "pvi-self-test": "pvi_extended",
    "discharge-until-empty": "battery_cells",
    "dcdc-idle": "dcdc",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize Button Platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]

    entities: list[E3DCButton] = []
    for description in BUTTONS:
        capability = _BUTTON_CAPABILITY_KEYS.get(description.key)
        if capability is not None and not coordinator.has_capability(capability):
            continue
        entities.append(E3DCButton(coordinator, description, entry.unique_id))

    for wallbox in coordinator.wallboxes:
        # Get the UID & Key for the given wallbox
        device_info = wallbox["deviceInfo"]
        unique_id = wallbox["key"]
        wallbox_key = wallbox["key"]

        wallbox_toggle_wallbox_phases_description = E3DCButtonEntityDescription(
            key=f"{wallbox_key}-toggle-wallbox-phases",
            translation_key="wallbox-toggle-wallbox-phases",
            icon="mdi:sine-wave",
            async_press_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_toggle_wallbox_phases(index)
            ),
        )
        entities.append(
            E3DCButton(
                coordinator,
                wallbox_toggle_wallbox_phases_description,
                unique_id,
                device_info,
            )
        )

        wallbox_toggle_wallbox_charging_description = E3DCButtonEntityDescription(
            key=f"{wallbox_key}-toggle-wallbox-charging",
            translation_key="wallbox-toggle-wallbox-charging",
            icon="mdi:car-electric",
            async_press_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_toggle_wallbox_charging(index)
            ),
        )
        entities.append(
            E3DCButton(
                coordinator,
                wallbox_toggle_wallbox_charging_description,
                unique_id,
                device_info,
            )
        )

        wallbox_abort_charging_description = E3DCButtonEntityDescription(
            key=f"{wallbox_key}-abort-charging",
            translation_key="wallbox-abort-charging",
            icon="mdi:stop-circle",
            async_press_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_abort_wallbox_charging(index)
            ),
        )
        entities.append(
            E3DCButton(
                coordinator,
                wallbox_abort_charging_description,
                unique_id,
                device_info,
            )
        )

        wallbox_charge_full_description = E3DCButtonEntityDescription(
            key=f"{wallbox_key}-charge-full",
            translation_key="wallbox-charge-full",
            icon="mdi:battery-charging-100",
            entity_registry_enabled_default=False,
            async_press_action=lambda coordinator, index=wallbox["index"]: (
                coordinator.async_wallbox_charge_full(index)
            ),
        )
        entities.append(
            E3DCButton(
                coordinator,
                wallbox_charge_full_description,
                unique_id,
                device_info,
            )
        )

    async_add_entities(entities)


class E3DCButton(CoordinatorEntity, ButtonEntity):
    """Custom E3DC Button Implementation."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: E3DCCoordinator,
        description: E3DCButtonEntityDescription,
        uid: str,
        device_info: DeviceInfo | None = None,
    ) -> None:
        """Initialize the Button."""
        super().__init__(coordinator)
        self.coordinator: E3DCCoordinator = coordinator
        self.entity_description: E3DCButtonEntityDescription = description
        self._attr_unique_id = f"{uid}_{description.key}"
        self._has_custom_icons: bool = self.entity_description.icon is not None
        if device_info is not None:
            self._deviceInfo = device_info
        else:
            self._deviceInfo = self.coordinator.device_info()

    @property
    def icon(self) -> str | None:
        """Return icon reference."""
        if self._has_custom_icons:
            return self.entity_description.icon

        return self._attr_icon

    async def async_press(self, **kwargs: Any) -> None:
        """Press the button and surface failures to Home Assistant."""
        action = self.entity_description.async_press_action
        if action is None:
            return
        result = await action(self.coordinator)
        if result is False:
            raise HomeAssistantError(f"Failed to press {self.entity_description.key}")

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return self._deviceInfo
