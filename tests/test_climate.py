"""Tests for the OJ Microline Thermostat climate entities."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_PRESET_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.climate.const import DATA_COMPONENT
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError

from custom_components.ojmicroline_thermostat.climate import OJMicrolineThermostat

from .conftest import WG4_HOST

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )


@pytest.fixture(name="setup_integration")
async def setup_integration_fixture(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_wg4_api: AiohttpClientMocker,
) -> AiohttpClientMocker:
    """Set up the integration and accept thermostat updates."""
    mock_wg4_api.post(
        f"{WG4_HOST}/api/thermostat",
        json={"Success": True},
        headers={"Content-Type": "application/json"},
    )
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    return mock_wg4_api


def _update_requests(aioclient_mock: AiohttpClientMocker) -> list[Any]:
    return [
        call
        for call in aioclient_mock.mock_calls
        if call[0] == "POST" and call[1].path == "/api/thermostat"
    ]


async def test_state(hass: HomeAssistant, setup_integration: object) -> None:
    """Test the state and attributes of a thermostat."""
    assert setup_integration
    state = hass.states.get("climate.roomname")
    assert state is not None
    assert state.state == "heat"
    assert state.attributes[ATTR_TEMPERATURE] == 26.0


async def test_native_temperatures(
    hass: HomeAssistant, setup_integration: object
) -> None:
    """The entity provides the native_ names that Home Assistant 2026.11 reads.

    Without them Home Assistant warns that the old names stop working in
    2027.11. Both names give the same values.
    """
    assert setup_integration
    state = hass.states.get("climate.roomname")
    assert state is not None
    entity = hass.data[DATA_COMPONENT].get_entity("climate.roomname")
    assert isinstance(entity, OJMicrolineThermostat)
    # pylint: disable-next=protected-access
    assert entity._attr_native_temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.native_current_temperature == entity.current_temperature
    assert (
        entity.native_current_temperature == state.attributes[ATTR_CURRENT_TEMPERATURE]
    )
    assert entity.native_target_temperature == entity.target_temperature == 26.0


async def test_set_temperature(
    hass: HomeAssistant, setup_integration: AiohttpClientMocker
) -> None:
    """Test setting the temperature updates the thermostat."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21.5},
        blocking=True,
    )

    requests = _update_requests(setup_integration)
    assert len(requests) == 1


async def test_set_preset_mode(
    hass: HomeAssistant, setup_integration: AiohttpClientMocker
) -> None:
    """Test setting a preset updates the thermostat."""
    state = hass.states.get("climate.roomname")
    assert state is not None
    preset = state.attributes["preset_modes"][0]

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_PRESET_MODE: preset},
        blocking=True,
    )

    assert len(_update_requests(setup_integration)) == 1


async def test_set_comfort_uses_stored_temperature(
    hass: HomeAssistant, setup_integration: AiohttpClientMocker
) -> None:
    """Test switching to comfort sends the thermostat's comfort temperature."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_PRESET_MODE: "comfort"},
        blocking=True,
    )

    requests = _update_requests(setup_integration)
    assert len(requests) == 1
    body = requests[0][2]
    assert body["RegulationMode"] == 2
    assert body["ComfortTemperature"] == 2500


async def test_set_comfort_uses_configured_temperature(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_integration: AiohttpClientMocker,
) -> None:
    """Test the configured comfort temperature takes precedence."""
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"comfort_temperature": 22.5}
    )
    # The options flow reloads the entry, which applies the options.
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_PRESET_MODE: "comfort"},
        blocking=True,
    )

    requests = _update_requests(setup_integration)
    assert requests[-1][2]["ComfortTemperature"] == 2250


async def test_preset_shown_right_away(
    hass: HomeAssistant, setup_integration: AiohttpClientMocker
) -> None:
    """Test the new preset is shown without waiting for a refresh."""
    assert setup_integration
    state = hass.states.get("climate.roomname")
    assert state is not None
    assert state.attributes["preset_mode"] != "comfort"

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_PRESET_MODE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_PRESET_MODE: "comfort"},
        blocking=True,
    )

    state = hass.states.get("climate.roomname")
    assert state is not None
    assert state.attributes["preset_mode"] == "comfort"
    assert state.attributes[ATTR_TEMPERATURE] == 25.0


async def test_removed_thermostat_unavailable(
    hass: HomeAssistant, setup_integration: object, mock_config_entry: MockConfigEntry
) -> None:
    """Test a thermostat removed from the account becomes unavailable."""
    assert setup_integration
    coordinator = mock_config_entry.runtime_data

    coordinator.async_set_updated_data({})
    await hass.async_block_till_done()

    state = hass.states.get("climate.roomname")
    assert state is not None
    assert state.state == "unavailable"


async def test_offline_thermostat(
    hass: HomeAssistant,
    setup_integration: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test a thermostat that the cloud calls offline can still be set.

    A change from the vendor's app was reported to wake such a thermostat
    (issue #523). What it reported last, such as that it was heating, is not
    what it does now.
    """
    coordinator = mock_config_entry.runtime_data
    serial = "42424242"

    coordinator.async_set_updated_data(
        {
            **coordinator.data,
            serial: replace(coordinator.data[serial], online=False, heating=True),
        }
    )
    await hass.async_block_till_done()

    heating = hass.states.get("binary_sensor.roomname_heating")
    assert heating is not None
    assert heating.state == "unavailable"
    state = hass.states.get("climate.roomname")
    assert state is not None
    assert state.state == "heat"
    assert state.attributes[ATTR_TEMPERATURE] == 26.0
    assert state.attributes[ATTR_CURRENT_TEMPERATURE] is None
    assert state.attributes.get("hvac_action") is None
    online = hass.states.get("binary_sensor.roomname_online")
    assert online is not None
    assert online.state == "off"
    # Another thermostat of the account is not touched by that.
    other = hass.states.get("climate.secondroom")
    assert other is not None
    assert other.attributes["hvac_action"] == "idle"

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21.5},
        blocking=True,
    )
    assert len(_update_requests(setup_integration)) == 1


@pytest.mark.parametrize(
    ("service", "data"),
    [
        (SERVICE_SET_PRESET_MODE, {ATTR_PRESET_MODE: "comfort"}),
        (SERVICE_SET_TEMPERATURE, {ATTR_TEMPERATURE: 21.5}),
    ],
)
async def test_update_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_wg4_api: AiohttpClientMocker,
    service: str,
    data: dict[str, Any],
) -> None:
    """Test a refused update is reported to the caller."""
    mock_wg4_api.post(f"{WG4_HOST}/api/thermostat", status=500)
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            service,
            {ATTR_ENTITY_ID: "climate.roomname", **data},
            blocking=True,
        )


async def test_wg4_presets(hass: HomeAssistant, setup_integration: object) -> None:
    """Test WG4 thermostats do not offer the vacation preset, which has no effect."""
    assert setup_integration

    state = hass.states.get("climate.roomname")

    assert state is not None
    assert "vacation" not in state.attributes["preset_modes"]
