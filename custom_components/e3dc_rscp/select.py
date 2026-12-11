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
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class E3DCSelectEntityDescription(SelectEntityDescription):
    """Derived helper for select entities."""

    async_select_option_action: (
        Callable[[E3DCCoordinator, str], Coroutine[Any, Any, bool]] | None
    ) = None


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize Select Platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]
    entities: list[E3DCSelect] = []

    # Regulator mode
    entities.append(
        E3DCSelect(
            coordinator,
            E3DCSelectEntityDescription(
                key="ems-regulator-mode",
                translation_key="ems-regulator-mode",
                icon="mdi:tune",
                entity_category=EntityCategory.CONFIG,
                options=["0", "1", "2"],  # will be updated from coordinator
                async_select_option_action=lambda coordinator, option: (
                    coordinator.async_set_regulator_mode(int(option))
                ),
            ),
            entry.unique_id,
        )
    )

    # Regulator strategy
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

    # Generator mode
    entities.append(
        E3DCSelect(
            coordinator,
            E3DCSelectEntityDescription(
                key="ems-generator-mode",
                translation_key="ems-generator-mode",
                icon="mdi:engine",
                entity_category=EntityCategory.CONFIG,
                options=["0", "1"],
                async_select_option_action=lambda coordinator, option: (
                    coordinator.async_set_generator_mode(int(option))
                ),
            ),
            entry.unique_id,
        )
    )

    for wallbox in coordinator.wallboxes:
        unique_id = list(wallbox["deviceInfo"]["identifiers"])[0][1]
        wallbox_key = wallbox["key"]

        # Wallbox mode
        entities.append(
            E3DCSelect(
                coordinator,
                E3DCSelectEntityDescription(
                    key=f"{wallbox_key}-wallbox-mode",
                    translation_key="wallbox-mode",
                    icon="mdi:ev-station",
                    entity_category=EntityCategory.CONFIG,
                    options=["0", "1", "2"],
                    async_select_option_action=lambda coordinator, option, idx=wallbox["index"]: (
                        coordinator.async_set_wallbox_mode(int(option), idx)
                    ),
                ),
                unique_id,
                wallbox["deviceInfo"],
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
        self._attr_current_option = self.coordinator.data.get(self.entity_description.key)
        if device_info is not None:
            self._deviceInfo = device_info
        else:
            self._deviceInfo = self.coordinator.device_info()

    @property
    def current_option(self) -> str | None:
        """Return the current option."""
        return str(self.coordinator.data.get(self.entity_description.key)) if self.coordinator.data.get(self.entity_description.key) is not None else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Process coordinator updates."""
        val = self.coordinator.data.get(self.entity_description.key)
        self._attr_current_option = str(val) if val is not None else None
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """Select an option."""
        self._attr_current_option = option
        self.async_write_ha_state()
        if self.entity_description.async_select_option_action is not None:
            await self.entity_description.async_select_option_action(self.coordinator, option)

    @property
    def device_info(self):
        """Return the device information."""
        return self._deviceInfo
