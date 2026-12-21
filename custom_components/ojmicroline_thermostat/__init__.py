"""OJMicroline Thermostat platform configuration."""

from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import async_get_integration

from .const import CONF_MODEL, CONFIG_FLOW_VERSION, DOMAIN, MODEL_WD5_SERIES
from .coordinator import (
    OJMicrolineConfigEntry,
    OJMicrolineDataUpdateCoordinator,
    device_in_account,
)
from .local import gateway_store

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry
    from homeassistant.helpers.typing import ConfigType

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)  # pylint: disable=invalid-name

CARD_URL = f"/{DOMAIN}/ojmicroline-schedule-card.js"
CARD_PATH = Path(__file__).parent / "frontend" / "ojmicroline-schedule-card.js"

PLATFORMS = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DATE,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.BUTTON,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:  # noqa: ARG001 # pylint: disable=unused-argument
    """Serve the bundled schedule card and load it in the frontend.

    Args:
    ----
        hass: The HomeAssistant instance.
        config: The configuration (unused; the integration is UI-only).

    Returns:
    -------
        Return true after setting up.

    """
    integration = await async_get_integration(hass, DOMAIN)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
    )
    # The version busts browser caches after an update.
    add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: OJMicrolineConfigEntry) -> bool:
    """Set up OJMicroline as config entry.

    Args:
    ----
        hass: The HomeAssistant instance.
        entry: The ConfigEntry containing the user input.

    Returns:
    -------
        Return true after setting up.

    """
    coordinator = OJMicrolineDataUpdateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Only after the platforms are up, so a failed setup leaves nothing running.
    coordinator.async_start_push(entry)

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: OJMicrolineConfigEntry
) -> bool:
    """Unload a config entry.

    Args:
    ----
        hass: The HomeAssistant instance.
        entry: The ConfigEntry containing the user input.

    Returns:
    -------
        Return true if unload was successful, false otherwise.

    """
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: OJMicrolineConfigEntry
) -> None:
    """Forget what the local gateway stored for a removed entry.

    Args:
    ----
        hass: The HomeAssistant instance.
        entry: The ConfigEntry that was removed.

    """
    await gateway_store(hass, entry.entry_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant,  # noqa: ARG001 # pylint: disable=unused-argument
    entry: OJMicrolineConfigEntry,
    device_entry: DeviceEntry,
) -> bool:
    """Allow deleting the device of a thermostat that is no longer in the account.

    Args:
    ----
        hass: The HomeAssistant instance.
        entry: The ConfigEntry the device belongs to.
        device_entry: The device to delete.

    Returns:
    -------
        Return true if the device may be deleted.

    """
    # Without loaded data it is unknown whether the thermostat still exists.
    if entry.state is not ConfigEntryState.LOADED:
        return False
    return not device_in_account(device_entry, entry.runtime_data.data)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate config entries from previous versions."""
    if config_entry.version > CONFIG_FLOW_VERSION:
        return False  # Downgrade from future version

    if config_entry.version == 1:
        # Version 1 only supported WD5; version 2 requires CONF_MODEL
        hass.config_entries.async_update_entry(
            config_entry,
            data={
                CONF_MODEL: MODEL_WD5_SERIES,
                **config_entry.data,
            },
            version=CONFIG_FLOW_VERSION,
        )

    return True
