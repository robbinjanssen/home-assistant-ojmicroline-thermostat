"""Tests for the OJ Microline Thermostat flash button."""

from typing import TYPE_CHECKING

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .conftest import WD5_HOST

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )

JSON_HEADERS = {"Content-Type": "application/json"}


async def _setup(
    hass: HomeAssistant,
    mock_wd5_config_entry: MockConfigEntry,
    mock_wd5_api: AiohttpClientMocker,
    response: dict[str, int],
) -> str:
    mock_wd5_api.post(
        f"{WD5_HOST}/api/Thermostat/FlashThermostat",
        json=response,
        headers=JSON_HEADERS,
    )
    mock_wd5_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_wd5_config_entry.entry_id)
    await hass.async_block_till_done()
    entity_ids = hass.states.async_entity_ids(BUTTON_DOMAIN)
    assert entity_ids
    return min(entity_ids)


async def test_flash_button(
    hass: HomeAssistant,
    mock_wd5_config_entry: MockConfigEntry,
    mock_wd5_api: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Test pressing the button flashes the display for ten seconds."""
    entity_id = await _setup(
        hass, mock_wd5_config_entry, mock_wd5_api, {"ErrorCode": 0}
    )
    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    assert entry.entity_category is EntityCategory.CONFIG

    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )

    calls = [
        data
        for method, url, data, _ in mock_wd5_api.mock_calls
        if method == "POST" and url.path == "/api/Thermostat/FlashThermostat"
    ]
    assert len(calls) == 1
    assert calls[0]["SecondFlash"] == 10


async def test_flash_button_refused(
    hass: HomeAssistant,
    mock_wd5_config_entry: MockConfigEntry,
    mock_wd5_api: AiohttpClientMocker,
) -> None:
    """Test a refused request is reported."""
    entity_id = await _setup(
        hass, mock_wd5_config_entry, mock_wd5_api, {"ErrorCode": 1}
    )

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )


@pytest.mark.usefixtures("mock_wg4_api")
async def test_no_button_for_wg4(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Test WG4 thermostats have no flash button."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.states.async_entity_ids(BUTTON_DOMAIN)
