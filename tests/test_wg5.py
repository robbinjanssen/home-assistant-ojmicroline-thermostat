"""Tests for WG5-series thermostats (UWG5)."""

from typing import TYPE_CHECKING

import pytest
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.climate import (
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.ojmicroline_thermostat.api import api_from_config_entry_data
from custom_components.ojmicroline_thermostat.const import DOMAIN

from .conftest import WG5_DATA, WG5_THERMOSTAT

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )


@pytest.fixture(name="climate_entity_id")
async def climate_entity_id_fixture(
    hass: HomeAssistant,
    mock_wg5_config_entry: MockConfigEntry,
    mock_wg5_api: AiohttpClientMocker,
) -> str:
    """Set up a WG5-series entry and return its climate entity."""
    assert mock_wg5_api
    mock_wg5_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_wg5_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_wg5_config_entry.state is ConfigEntryState.LOADED
    return "climate.bathroom"


@pytest.mark.parametrize(
    ("entity_id", "state"),
    [
        ("climate.bathroom", "heat"),
        ("binary_sensor.bathroom_heating", "on"),
        ("binary_sensor.bathroom_online", "on"),
        ("sensor.bathroom_temperature_room", "21.0"),
        ("sensor.bathroom_temperature_floor", "19.0"),
        ("sensor.bathroom_sensor_mode", "Floor"),
    ],
)
async def test_entities(
    hass: HomeAssistant, climate_entity_id: str, entity_id: str, state: str
) -> None:
    """Test a WG5-series thermostat creates its entities, without errors."""
    assert climate_entity_id
    entity_state = hass.states.get(entity_id)
    assert entity_state is not None
    assert entity_state.state == state


async def test_no_schedule_sensor(
    hass: HomeAssistant,
    mock_wg5_config_entry: MockConfigEntry,
    mock_wg5_api: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A WG5 thermostat gets no schedule sensor, which cannot read its schedule.

    The library passes the schedule of a WG5 thermostat on in the cloud's own
    format (issue 496). A schedule sensor that version 2.6.0 left in the
    entity registry is removed.
    """
    assert mock_wg5_api
    mock_wg5_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{WG5_THERMOSTAT}_schedule",
        config_entry=mock_wg5_config_entry,
        suggested_object_id="bathroom_schedule",
    )
    assert await hass.config_entries.async_setup(mock_wg5_config_entry.entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(stale.entity_id) is None
    assert hass.states.get("sensor.bathroom_schedule") is None
    assert "Error adding entity" not in caplog.text

    # Nor can its schedule be changed here.
    with pytest.raises(ServiceValidationError, match="no schedule"):
        await hass.services.async_call(
            DOMAIN,
            "set_schedule",
            {
                ATTR_ENTITY_ID: "climate.bathroom",
                "days": ["monday"],
                "events": [{"time": "06:00", "temperature": 21.5}],
            },
            blocking=True,
        )


async def test_presets(hass: HomeAssistant, climate_entity_id: str) -> None:
    """Test the presets offered for a WG5-series thermostat."""
    state = hass.states.get(climate_entity_id)
    assert state is not None
    assert state.attributes["preset_modes"] == [
        "schedule",
        "manual",
        "comfort",
        "vacation",
        "frost_protection",
    ]


async def test_set_temperature(
    hass: HomeAssistant, climate_entity_id: str, mock_wg5_api: AiohttpClientMocker
) -> None:
    """Test setting the temperature puts the thermostat in manual mode."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: climate_entity_id, ATTR_TEMPERATURE: 21.5},
        blocking=True,
    )

    requests = [
        call
        for call in mock_wg5_api.mock_calls
        if call[0] == "PUT" and call[1].path.endswith("/mode")
    ]
    assert len(requests) == 1
    assert requests[0][2]["Setpoint"] == 21.5


@pytest.mark.parametrize(
    ("identity_host", "expected"),
    [
        (None, "identity.ojmicroline.com"),
        ("", "identity.ojmicroline.com"),
        ("identity.njoy.warmlyyours.com", "identity.njoy.warmlyyours.com"),
    ],
)
def test_identity_host(identity_host: str | None, expected: str) -> None:
    """Test the identity host override, falling back to the library default."""
    data = dict(WG5_DATA)
    if identity_host is not None:
        data["identity_host"] = identity_host

    api = api_from_config_entry_data(data)

    assert api.identity_host == expected
    assert api.host == "user-api.ojmicroline.com"
