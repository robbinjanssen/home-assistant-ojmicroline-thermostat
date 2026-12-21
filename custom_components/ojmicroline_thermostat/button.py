"""Flash button for WD5-series thermostats."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory

from .helpers import is_wd5
from .models import OJMicrolineEntity

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import OJMicrolineConfigEntry, OJMicrolineDataUpdateCoordinator

FLASH_SECONDS = 10


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: OJMicrolineConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the flash buttons."""
    coordinator = entry.runtime_data
    async_add_entities(
        OJMicrolineFlashButton(coordinator, idx)
        for idx, thermostat in coordinator.data.items()
        if is_wd5(thermostat)
    )


class OJMicrolineFlashButton(OJMicrolineEntity, ButtonEntity):
    """Makes the display of the thermostat flash, to tell it apart."""

    _attr_has_entity_name = True
    _attr_translation_key = "flash_display"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:flash"

    def __init__(self, coordinator: OJMicrolineDataUpdateCoordinator, idx: str) -> None:
        """Initialise the entity."""
        super().__init__(coordinator, idx)
        self._attr_unique_id = f"{idx}_flash_display"

    async def async_press(self) -> None:
        """Flash the display."""
        await self.coordinator.async_flash_thermostat(self.thermostat, FLASH_SECONDS)
