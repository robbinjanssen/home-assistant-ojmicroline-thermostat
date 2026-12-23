"""Tests for WD5-series thermostats."""

from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import (
    ATTR_PRESET_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from ojmicroline_thermostat.const import REGULATION_COMFORT

from custom_components.ojmicroline_thermostat.helpers import format_wd5

from .conftest import DOMAIN, WD5_HOST

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )


@pytest.fixture(name="climate_entity_id")
async def climate_entity_id_fixture(
    hass: HomeAssistant,
    mock_wd5_config_entry: MockConfigEntry,
    mock_wd5_api: AiohttpClientMocker,
) -> str:
    """Set up a WD5-series entry and return its first climate entity."""
    assert mock_wd5_api
    mock_wd5_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_wd5_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_wd5_config_entry.state is ConfigEntryState.LOADED
    return min(hass.states.async_entity_ids(CLIMATE_DOMAIN))


def _group_updates(aioclient_mock: AiohttpClientMocker) -> int:
    return sum(
        1
        for call in aioclient_mock.mock_calls
        if call[1].path == "/api/Group/UpdateGroup"
    )


async def test_setup(hass: HomeAssistant, climate_entity_id: str) -> None:
    """Test a WD5-series thermostat creates its entities."""
    assert hass.states.get(climate_entity_id) is not None
    assert len(hass.states.async_all()) > 5


async def test_set_temperature(
    hass: HomeAssistant, climate_entity_id: str, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test setting the temperature updates the thermostat group."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: climate_entity_id, ATTR_TEMPERATURE: 21.5},
        blocking=True,
    )

    assert _group_updates(mock_wd5_api) == 1


async def test_set_presets(
    hass: HomeAssistant, climate_entity_id: str, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test every preset updates the thermostat group."""
    state = hass.states.get(climate_entity_id)
    assert state is not None
    presets = state.attributes["preset_modes"]

    for preset in presets:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_PRESET_MODE,
            {ATTR_ENTITY_ID: climate_entity_id, ATTR_PRESET_MODE: preset},
            blocking=True,
        )

    assert _group_updates(mock_wd5_api) == len(presets)


async def test_set_comfort_uses_stored_temperature(
    hass: HomeAssistant, climate_entity_id: str, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test switching to comfort sends the thermostat's comfort setpoint."""
    assert climate_entity_id == "climate.gang"

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: climate_entity_id, ATTR_PRESET_MODE: "comfort"},
        blocking=True,
    )

    updates = [
        call[2]
        for call in mock_wd5_api.mock_calls
        if call[1].path == "/api/Group/UpdateGroup"
    ]
    assert updates[-1]["SetGroup"]["ComfortSetpoint"] == 2300


def _thermostat_requests(
    aioclient_mock: AiohttpClientMocker, path: str
) -> list[dict[str, Any]]:
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if call[1].path == f"/api/Thermostat/{path}"
    ]


def _answer(aioclient_mock: AiohttpClientMocker, path: str, error_code: int) -> None:
    aioclient_mock.post(
        f"{WD5_HOST}/api/Thermostat/{path}",
        json={"ErrorCode": error_code},
        headers={"Content-Type": "application/json"},
    )


async def test_set_thermostat_mode(
    hass: HomeAssistant,
    climate_entity_id: str,
    mock_wd5_api: AiohttpClientMocker,
    mock_wd5_config_entry: MockConfigEntry,
) -> None:
    """Test the mode of one thermostat is set without changing its group.

    The dates it keeps go back as the API sent them, not moved by the UTC
    offset (library PR 742): a vacation would move a day otherwise.
    """
    _answer(mock_wd5_api, "UpdateThermostat", 0)

    await hass.services.async_call(
        DOMAIN,
        "set_thermostat_mode",
        {ATTR_ENTITY_ID: climate_entity_id, "preset": "comfort", "temperature": 22.5},
        blocking=True,
    )

    updates = _thermostat_requests(mock_wd5_api, "UpdateThermostat")
    assert len(updates) == 1
    assert updates[0]["SetThermostat"]["RegulationMode"] == REGULATION_COMFORT
    assert updates[0]["SetThermostat"]["ComfortSetpoint"] == 2250
    assert _group_updates(mock_wd5_api) == 0

    thermostat = mock_wd5_config_entry.runtime_data.data[updates[0]["ThermostatID"]]
    assert thermostat.vacation_begin_time is not None
    assert thermostat.vacation_begin_time.utcoffset()
    sent = updates[0]["SetThermostat"]
    assert sent["VacationBeginDay"] == format_wd5(thermostat.vacation_begin_time)
    assert sent["VacationEndDay"] == format_wd5(thermostat.vacation_end_time)
    assert sent["BoostEndTime"] == format_wd5(thermostat.boost_end_time)


async def test_set_thermostat_mode_refused(
    hass: HomeAssistant, climate_entity_id: str, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a refused mode of one thermostat is reported."""
    _answer(mock_wd5_api, "UpdateThermostat", 1)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_thermostat_mode",
            {ATTR_ENTITY_ID: climate_entity_id, "preset": "manual"},
            blocking=True,
        )


async def test_flash_thermostat(
    hass: HomeAssistant, climate_entity_id: str, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test the flash action sends how long the thermostat flashes."""
    _answer(mock_wd5_api, "FlashThermostat", 0)

    await hass.services.async_call(
        DOMAIN,
        "flash_thermostat",
        {ATTR_ENTITY_ID: climate_entity_id, "seconds": 5},
        blocking=True,
    )

    flashes = _thermostat_requests(mock_wd5_api, "FlashThermostat")
    assert [flash["SecondFlash"] for flash in flashes] == [5]


@pytest.mark.usefixtures("mock_wg4_api")
async def test_thermostat_actions_need_wd5(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Test the actions on one thermostat are refused for the WG4 series."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    entity_id = min(hass.states.async_entity_ids(CLIMATE_DOMAIN))

    for service, data in (
        ("flash_thermostat", {}),
        ("set_thermostat_mode", {"preset": "manual"}),
    ):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
            )
