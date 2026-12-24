"""E3DC Select platform."""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.components.select import (
    SelectEntity,
    SelectEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class E3DCSelectEntityDescription(SelectEntityDescription):
    """Derived helper for select entities."""

    async_select_option_action: (
        Callable[[E3DCCoordinator, str], Coroutine[Any, Any, Any]] | None
    ) = None


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize Select Platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]
    entities: list[E3DCSelect] = []

    if coordinator.has_capability("regulator"):
        entities.append(
            E3DCSelect(
                coordinator,
                E3DCSelectEntityDescription(
                    key="ems-regulator-mode",
                    translation_key="ems-regulator-mode",
                    icon="mdi:tune",
                    entity_category=EntityCategory.CONFIG,
                    options=coordinator.regulator_mode_options,
                    async_select_option_action=lambda coordinator, option: (
                        coordinator.async_set_regulator_mode(int(option))
                    ),
                ),
                entry.unique_id,
            )
        )
        entities.append(
            E3DCSelect(
                coordinator,
                E3DCSelectEntityDescription(
                    key="ems-regulator-strategy",
                    translation_key="ems-regulator-strategy",
                    icon="mdi:stratagem",
                    entity_category=EntityCategory.CONFIG,
                    options=["0", "1", "2"],
                    async_select_option_action=lambda coordinator, option: (
                        coordinator.async_set_regulator_strategy(int(option))
                    ),
                ),
                entry.unique_id,
            )
        )

    if coordinator.has_capability("generator"):
        entities.append(
            E3DCSelect(
                coordinator,
                E3DCSelectEntityDescription(
                    key="ems-generator-mode",
                    translation_key="ems-generator-mode",
                    icon="mdi:engine",
                    entity_category=EntityCategory.CONFIG,
                    options=["1", "2"],
                    async_select_option_action=lambda coordinator, option: (
                        coordinator.async_set_generator_mode(int(option))
                    ),
                ),
                entry.unique_id,
            )
        )

    async_add_entities(entities)


class E3DCSelect(CoordinatorEntity, SelectEntity):
    """Custom E3DC Select Implementation."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: E3DCCoordinator,
        description: E3DCSelectEntityDescription,
        uid: str,
        device_info=None,
    ) -> None:
        """Initialize the Select."""
        super().__init__(coordinator)
        self.coordinator: E3DCCoordinator = coordinator
        self.entity_description: E3DCSelectEntityDescription = description
        self._attr_unique_id = f"{uid}_{description.key}"
        self._attr_options = list(description.options)
        self._attr_current_option = self._valid_option(
            self.coordinator.data.get(self.entity_description.key)
        )
        if device_info is not None:
            self._deviceInfo = device_info
        else:
            self._deviceInfo = self.coordinator.device_info()

    def _valid_option(self, value: Any) -> str | None:
        """Return a select option only if it is part of the options list."""
        if value is None:
            return None
        option = str(value)
        return option if option in self._attr_options else None

    @property
    def current_option(self) -> str | None:
        """Return the current option."""
        return self._valid_option(
            self.coordinator.data.get(self.entity_description.key)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Process coordinator updates."""
        self._attr_current_option = self._valid_option(
            self.coordinator.data.get(self.entity_description.key)
        )
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """Select an option and only show it after the write succeeded."""
        action = self.entity_description.async_select_option_action
        if action is None:
            return
        result = await action(self.coordinator, option)
        if result is False:
            raise HomeAssistantError(
                f"Failed to set {self.entity_description.key} to {option}"
            )
        self._attr_current_option = self._valid_option(
            self.coordinator.data.get(self.entity_description.key)
        )
        self.async_write_ha_state()

    @property
    def device_info(self):
        """Return the device information."""
        return self._deviceInfo
