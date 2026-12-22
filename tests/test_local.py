"""Tests for the local gateway of WG4-series and WD5-series accounts.

The gateway itself is tested in the library. Here it does not listen on a
port: the tests let it report as if a thermostat were connected.
"""

import json
import ssl
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import aiohttp
import pytest
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.climate import (
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.components.number import (
    ATTR_VALUE,
    SERVICE_SET_VALUE,
)
from homeassistant.components.number import (
    DOMAIN as NUMBER_DOMAIN,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from ojmicroline_thermostat import (
    WD5_R1099,
    WG4_NORTH_AMERICA,
    DeviceProfile,
    GatewayMode,
    OJMicrolineConnectionError,
    OJMicrolineError,
    OJMicrolineScheduleError,
    OJMicrolineTimeoutError,
    OJMicrolineUnconfirmedError,
    UpstreamStatus,
    WD5Gateway,
    WG4Gateway,
)
from ojmicroline_thermostat.const import (
    REGULATION_COMFORT,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    REGULATION_VACATION,
)
from ojmicroline_thermostat.gateway.protobuf import encode_field, encode_frame
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.ojmicroline_thermostat import local
from custom_components.ojmicroline_thermostat.const import (
    PUSH_UPDATE_INTERVAL,
    UPDATE_INTERVAL,
)
from custom_components.ojmicroline_thermostat.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.ojmicroline_thermostat.helpers import thermostat_name

from . import load_fixture
from .conftest import DOMAIN, WD5_DATA, WD5_HOST, WG4_DATA, WG4_HOST

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant, State
    from homeassistant.helpers import issue_registry as ir
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMocker,
    )

ENTRY_ID = "01JOJMICROLINE"
STORE_KEY = f"{DOMAIN}.{ENTRY_ID}.gateway"
# The thermostats in the fixture of the cloud API.
SERIAL = "42424242"
OTHER = "42424243"
# Those of the WD5-series account, which is of the SWATT app.
WD5_SERIAL = "800747"
WD5_OTHER = "800857"

MODULE = "custom_components.ojmicroline_thermostat"
JSON = {"Content-Type": "application/json"}

# The function that creates the certificate; the tests replace it in the
# module, so it is kept here for the test of the function itself.
load_ssl_context = local._load_ssl_context  # pylint: disable=protected-access

# The two answers of OJ's gateway, with made-up content.
PROFILE = DeviceProfile(
    configuration=encode_frame(encode_field(10, b"configuration")),
    support=encode_frame(encode_field(18, b"support")),
)


def _snapshot() -> dict[str, Any]:
    """Return the thermostats of the cloud fixture as a stored snapshot."""
    groups = json.loads(load_fixture("wg4_group.json"))["Groups"]
    return {
        item["SerialNumber"]: item
        for group in groups
        for item in group["Thermostats"]
        if item
    }


def _stored(*, profile: bool = True) -> dict[str, Any]:
    """Return what the gateway stored after a thermostat was relayed."""
    return {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "snapshot": _snapshot(),
            "profiles": {SERIAL: PROFILE.to_dict()} if profile else {},
        },
    }


def _entry(mode: str, **options: Any) -> MockConfigEntry:
    """Return the config entry of a WG4-series account in a connection mode."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="OJ Microline Thermostat (user@example.com)",
        version=2,
        data=WG4_DATA,
        options={"connection_mode": mode, **options},
        entry_id=ENTRY_ID,
    )


def _wd5_entry(mode: str, **options: Any) -> MockConfigEntry:
    """Return the config entry of a WD5-series account in a connection mode."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="OJ Microline Thermostat (user@example.com)",
        version=2,
        data=WD5_DATA,
        options={"connection_mode": mode, **options},
        entry_id=ENTRY_ID,
    )


def _gateway(entry: MockConfigEntry) -> WG4Gateway:
    gateway: WG4Gateway = entry.runtime_data.local.gateway
    return gateway


def _report(entry: MockConfigEntry, serial: str, **fields: Any) -> None:
    """Let the gateway report something, as if a thermostat sent it.

    The thermostat counts as connected, answered locally, until it reports
    that it is offline.
    """
    gateway = _gateway(entry)
    links = gateway._links  # pylint: disable=protected-access
    if fields.get("Online") is False:
        links.pop(serial, None)
    elif serial not in links:
        links[serial] = Mock(upstream=None)
        # As the gateway does for a thermostat that logged in.
        if gateway.on_connected is not None:
            gateway.on_connected(serial)
    report = gateway.on_state
    assert report is not None
    report(serial, fields)


async def _deliver(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Hand what the thermostats reported to Home Assistant.

    This is what the library's subscription does; the tests do not start one.
    """
    coordinator = entry.runtime_data
    for thermostat in await coordinator.local.api.get_notifications():
        coordinator._async_handle_push_thermostat(thermostat)  # pylint: disable=protected-access
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, entity_id: str) -> State:
    """Return the state of an entity that has to exist."""
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _requests(aioclient_mock: AiohttpClientMocker, path: str) -> int:
    return sum(1 for call in aioclient_mock.mock_calls if call[1].path == path)


@pytest.fixture(name="listener", autouse=True)
def listener_fixture() -> Generator[AsyncMock]:
    """Keep the gateway from listening on a port and from creating a certificate."""
    with (
        patch(
            f"{MODULE}.local._load_ssl_context",
            return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER),
        ),
        patch(f"{MODULE}.local.WG4Gateway.start", new_callable=AsyncMock) as start,
        patch(f"{MODULE}.local.WG4Gateway.stop", new_callable=AsyncMock),
        patch(f"{MODULE}.local.WD5Gateway.start", start),
        patch(f"{MODULE}.local.WD5Gateway.stop", new_callable=AsyncMock),
    ):
        yield start


@pytest.mark.usefixtures("mock_wg4_api")
async def test_setup_and_unload(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    listener: AsyncMock,
) -> None:
    """Test the gateway runs with the entry, and stores the snapshot."""
    entry = _entry("relay")
    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.local.mode is GatewayMode.RELAY
    gateway = _gateway(entry)
    assert gateway.mode is GatewayMode.RELAY
    listener.assert_awaited_once()
    # Only the thermostats of the account may connect.
    assert gateway.allowed_serials == {SERIAL, OTHER}
    # No thermostat connected yet, so both are as the cloud describes them.
    assert _state(hass, "climate.roomname").state == "heat"
    assert _state(hass, "climate.secondroom").state == "heat"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    gateway.stop.assert_awaited_once()
    assert hass_storage[STORE_KEY]["data"]["snapshot"] == _snapshot()

    # Removing the entry forgets what was stored.
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert STORE_KEY not in hass_storage


@pytest.mark.usefixtures("mock_wg4_api")
async def test_cloud_mode_has_no_gateway(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, listener: AsyncMock
) -> None:
    """Test nothing listens unless a local connection mode is chosen."""
    await _setup(hass, mock_config_entry)

    assert mock_config_entry.runtime_data.local is None
    listener.assert_not_awaited()
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["gateway"] is None


@pytest.mark.usefixtures("mock_wd5_api")
async def test_unknown_brand_has_no_gateway(
    hass: HomeAssistant, listener: AsyncMock
) -> None:
    """Test the connection mode means nothing without a known device gateway."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        # Microtemp, whose device gateway is not known.
        data={**WD5_DATA, "customer_id": 111},
        options={"connection_mode": "relay"},
    )
    await _setup(hass, entry)

    assert entry.runtime_data.local is None
    listener.assert_not_awaited()


def test_endpoint_for() -> None:
    """Test which device gateway the thermostats of an account look for."""
    assert local.endpoint_for(WG4_DATA) is WG4_NORTH_AMERICA
    # Schlüter in North America, where schluter-local comes from.
    assert local.endpoint_for({**WG4_DATA, "application": 7}) is WG4_NORTH_AMERICA
    # Danfoss LX, whose thermostats may look elsewhere.
    assert local.endpoint_for({**WG4_DATA, "application": 4}) is None
    # Without a customer ID the account is of the SWATT app.
    assert local.endpoint_for(WD5_DATA) is WD5_R1099
    schluter = local.endpoint_for({**WD5_DATA, "customer_id": 3})
    assert schluter is not None
    assert schluter.host == "owd5-sl003-thermostat.ojelectronics.com"
    oj_microline = local.endpoint_for({**WD5_DATA, "customer_id": 1})
    assert oj_microline is not None
    assert oj_microline.host == "owd5-oj001-thermostat.ojelectronics.com"
    # Microtemp, whose thermostats may look elsewhere.
    assert local.endpoint_for({**WD5_DATA, "customer_id": 111}) is None
    assert local.endpoint_for({"model": "WG5 series"}) is None


@pytest.mark.usefixtures("mock_wd5_api")
async def test_wd5_setup(hass: HomeAssistant, listener: AsyncMock) -> None:
    """Test a WD5-series account gets a gateway, and reports through it."""
    entry = _wd5_entry("local")
    with patch(f"{MODULE}.push.WD5PushClient.start") as hub:
        await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    listener.assert_awaited_once()
    # The thermostats report to the gateway, so the hub of the cloud is not used.
    hub.assert_not_called()
    gateway = entry.runtime_data.local.gateway
    assert isinstance(gateway, WD5Gateway)
    assert gateway.mode is GatewayMode.LOCAL
    assert gateway.endpoint is WD5_R1099
    assert gateway.allowed_serials == {WD5_SERIAL, WD5_OTHER}
    # A WD5 thermostat has no profile, and needs none to be answered.
    assert entry.runtime_data.local.profiles == {}
    assert await local.async_profiles(hass, entry) is None

    _report(entry, WD5_SERIAL, Online=True, RoomTemperature=2175, Heating=True)
    await _deliver(hass, entry)
    state = _state(hass, "climate.woonkamer")
    assert state.attributes["hvac_action"] == "heating"
    # The other thermostat never connected, and is still the cloud's.
    assert _state(hass, "climate.gang").attributes["hvac_action"] == "idle"

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["gateway"]["mode"] == "local"
    assert diagnostics["gateway"]["profiles"] == 0


async def test_wd5_set_temperature_goes_to_the_gateway(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a thermostat on the gateway is set directly, another in the cloud."""
    entry = _wd5_entry("relay", use_comfort_mode=True, comfort_mode_duration=90)
    await _setup(hass, entry)
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.woonkamer", ATTR_TEMPERATURE: 21},
        blocking=True,
    )

    send.assert_awaited_once()
    arguments = send.await_args
    assert arguments is not None
    assert arguments.args == (WD5_SERIAL, REGULATION_COMFORT, 2100)
    # The comfort hold ends after the chosen duration, in thermostat time.
    assert arguments.kwargs["end"] is not None
    assert arguments.kwargs["known"]["SerialNumber"] == WD5_SERIAL
    assert _requests(mock_wd5_api, "/api/Group/UpdateGroup") == 0

    # A thermostat that never connected to the gateway is set in the cloud.
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.gang", ATTR_TEMPERATURE: 20},
        blocking=True,
    )
    send.assert_awaited_once()
    assert _requests(mock_wd5_api, "/api/Group/UpdateGroup") == 1


async def test_wd5_relayed_thermostat_is_set_through_the_cloud(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a relayed WD5 thermostat is set in the cloud, so the app shows it.

    The cloud keeps the mode of a group and ignores what the thermostat
    reports. Only when the cloud cannot be reached does the gateway step in.
    """
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    gateway = _gateway(entry)
    send = AsyncMock()
    gateway.set_mode = send  # type: ignore[method-assign]
    gateway.is_relayed = Mock(return_value=True)  # type: ignore[method-assign]
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.woonkamer", ATTR_TEMPERATURE: 21},
        blocking=True,
    )
    send.assert_not_awaited()
    assert _requests(mock_wd5_api, "/api/Group/UpdateGroup") == 1

    coordinator = entry.runtime_data
    with patch.object(
        coordinator,
        "_async_update_group",
        AsyncMock(side_effect=OJMicrolineConnectionError("unreachable")),
    ):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: "climate.woonkamer", ATTR_TEMPERATURE: 22},
            blocking=True,
        )
        send.assert_awaited_once()
        assert send.await_args is not None
        assert send.await_args.args == (WD5_SERIAL, REGULATION_MANUAL, 2200)

        # Frost protection falls back to the gateway as well.
        await coordinator.async_set_regulation_mode(
            coordinator.data[WD5_SERIAL], REGULATION_FROST_PROTECTION
        )
        assert send.await_count == 2
        assert send.await_args is not None
        assert send.await_args.args[1] == REGULATION_FROST_PROTECTION

        # The vacation is set in the cloud only.
        with pytest.raises(OJMicrolineConnectionError, match="unreachable"):
            await coordinator.async_set_regulation_mode(
                coordinator.data[WD5_SERIAL], REGULATION_VACATION
            )
    assert send.await_count == 2


@pytest.mark.usefixtures("mock_wd5_api")
async def test_wd5_options_flow(hass: HomeAssistant, listener: AsyncMock) -> None:
    """Test a WD5-series account can go local only without the relay first."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=WD5_DATA)
    await _setup(hass, entry)
    chosen = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "local",
    }

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], chosen
    )
    assert result["step_id"] == "gateway"
    assert result["description_placeholders"] == {
        "hostname": "owd5-r1099-thermostat.ojelectronics.com",
        "ip": "10.10.10.10",
        "port": "9513",
    }

    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    listener.assert_awaited_once()
    assert isinstance(entry.runtime_data.local.gateway, WD5Gateway)


@pytest.mark.usefixtures("mock_wg4_api")
async def test_port_in_use_retries_setup(
    hass: HomeAssistant, listener: AsyncMock
) -> None:
    """Test the setup is retried when the gateway cannot listen."""
    listener.side_effect = OJMicrolineConnectionError(
        "Unable to listen on port 9533: address already in use"
    )
    entry = _entry("relay")
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.usefixtures("mock_wg4_api")
async def test_thermostat_reports_through_the_gateway(hass: HomeAssistant) -> None:
    """Test what a thermostat reports to the gateway reaches its entities."""
    entry = _entry("local")
    await _setup(hass, entry)

    _report(entry, SERIAL, Online=True)
    _report(entry, SERIAL, Temperature=1950, Heating=True)
    await _deliver(hass, entry)

    state = _state(hass, "climate.roomname")
    assert state.attributes["current_temperature"] == 19.5
    assert state.attributes["hvac_action"] == "heating"
    # The other thermostat never connected, and is still the cloud's.
    assert _state(hass, "climate.secondroom").attributes["hvac_action"] == "idle"

    assert _state(hass, "binary_sensor.roomname_heating").state == "on"

    # Once it disconnects, the thermostat is offline whatever the cloud says:
    # in local mode it does not reach the cloud. What it reported last, that
    # it was heating, is not what it does now.
    _report(entry, SERIAL, Online=False)
    await _deliver(hass, entry)
    assert _state(hass, "binary_sensor.roomname_online").state == "off"
    assert _state(hass, "binary_sensor.roomname_heating").state == STATE_UNAVAILABLE
    assert _state(hass, "climate.roomname").state == STATE_UNAVAILABLE
    # The thermostat the cloud serves is not touched by that.
    assert _state(hass, "climate.secondroom").state != STATE_UNAVAILABLE


@pytest.mark.usefixtures("mock_wg4_api")
async def test_relayed_thermostat_that_left_is_the_clouds(
    hass: HomeAssistant,
) -> None:
    """Test a thermostat that left a relaying gateway is as the cloud says.

    It may connect to OJ's gateway directly then, which the cloud knows.
    """
    entry = _entry("relay")
    await _setup(hass, entry)
    _report(entry, SERIAL, Online=True)
    _report(entry, SERIAL, Online=False)
    await _deliver(hass, entry)
    assert _state(hass, "binary_sensor.roomname_online").state == "on"


async def test_set_temperature_goes_to_the_gateway(
    hass: HomeAssistant, mock_wg4_api: AiohttpClientMocker
) -> None:
    """Test a new temperature goes to the thermostat, not to the cloud."""
    entry = _entry("relay")
    await _setup(hass, entry)
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True)
    await _deliver(hass, entry)

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21},
        blocking=True,
    )

    send.assert_awaited_once_with(SERIAL, REGULATION_MANUAL, 2100)
    assert _requests(mock_wg4_api, "/api/thermostat") == 0
    assert _state(hass, "climate.roomname").attributes[ATTR_TEMPERATURE] == 21

    # An error of the gateway, such as a thermostat that went away, is shown.
    send.side_effect = OJMicrolineConnectionError("The thermostat is not connected")
    with pytest.raises(HomeAssistantError, match="not connected"):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 22},
            blocking=True,
        )


async def test_local_only_without_the_cloud(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test local only works from what was stored, with the cloud unreachable."""
    hass_storage[STORE_KEY] = _stored()
    aioclient_mock.post(f"{WG4_HOST}/api/authenticate/user", status=500)
    entry = _entry("local", use_comfort_mode=True)
    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    gateway = _gateway(entry)
    assert gateway.mode is GatewayMode.LOCAL
    assert gateway.profiles == {SERIAL: PROFILE}
    # A thermostat with a profile belongs on the gateway: until it connects
    # it is offline, whatever the stored snapshot says.
    assert _state(hass, "binary_sensor.roomname_online").state == "off"

    send = AsyncMock()
    gateway.set_mode = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True, RegulationMode=1)
    await _deliver(hass, entry)
    state = _state(hass, "climate.roomname")
    assert state.attributes["preset_modes"] == ["schedule", "manual"]
    assert state.attributes["preset_mode"] == "schedule"

    # The option asks for comfort mode, which needs the cloud; without it a
    # new temperature is a manual one.
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21},
        blocking=True,
    )
    send.assert_awaited_once_with(SERIAL, REGULATION_MANUAL, 2100)
    # The energy usage is the cloud's, and the cloud is not asked.
    assert _requests(aioclient_mock, "/api/energyusage") == 0
    assert entry.runtime_data.data[SERIAL].energy is None


async def test_energy_usage_while_relayed(
    hass: HomeAssistant, mock_wg4_api: AiohttpClientMocker
) -> None:
    """Test a relayed thermostat still gets its energy usage from the cloud."""
    entry = _entry("relay")
    await _setup(hass, entry)

    assert _requests(mock_wg4_api, "/api/energyusage") > 0
    assert entry.runtime_data.data[SERIAL].energy is not None


async def test_rejected_password_keeps_thermostats_working(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test a password the cloud refuses asks for a new one, and nothing more."""
    hass_storage[STORE_KEY] = _stored()
    aioclient_mock.post(
        f"{WG4_HOST}/api/authenticate/user", json={"ErrorCode": 1}, headers=JSON
    )
    entry = _entry("relay")
    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("climate.roomname") is not None
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert _requests(aioclient_mock, "/api/energyusage") == 0


@pytest.mark.usefixtures("mock_wg4_api")
async def test_profile_is_stored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a profile the gateway records survives a restart."""
    entry = _entry("relay")
    await _setup(hass, entry)
    record = _gateway(entry).on_profile
    assert record is not None

    # The gateway keeps the profile itself, and tells its listener.
    _gateway(entry).profiles[SERIAL] = PROFILE
    record(SERIAL, PROFILE)
    known = await local.async_profiles(hass, entry)
    assert known is not None
    assert known[0] == {SERIAL}
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=local.PROFILE_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()

    assert hass_storage[STORE_KEY]["data"]["profiles"] == {SERIAL: PROFILE.to_dict()}


@pytest.mark.usefixtures("mock_wg4_api")
async def test_damaged_profile_is_ignored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a stored profile that cannot be used is removed.

    Left in the store it would still count as a profile, and the options
    would let the thermostat go local only, where it cannot be answered.
    """
    stored = _stored()
    stored["data"]["profiles"][SERIAL] = {"configuration": "00", "support": "00"}
    hass_storage[STORE_KEY] = stored
    entry = _entry("relay")
    # Before the entry is loaded the store is all there is to go by.
    entry.add_to_hass(hass)
    known = await local.async_profiles(hass, entry)
    assert known is not None
    assert known[0] == set()

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not _gateway(entry).profiles
    assert "Removing a stored profile that is damaged" in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[STORE_KEY]["data"]["profiles"] == {}


@pytest.mark.usefixtures("mock_wg4_api")
async def test_issue_when_no_thermostat_connects(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Test a repair issue points at the DNS record, until a thermostat connects."""
    issue_id = f"gateway_no_thermostat_{ENTRY_ID}"
    entry = _entry("relay")
    await _setup(hass, entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=local.CONNECT_GRACE + 1)
    )
    await hass.async_block_till_done()

    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {
        "hostname": "na-thermos.ojelectronics.com",
        "ip": "10.10.10.10",
        "port": "9533",
    }

    _report(entry, SERIAL, Online=True)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.usefixtures("mock_wg4_api")
async def test_no_issue_when_a_thermostat_connected(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Test there is nothing to repair once a thermostat found its way."""
    entry = _entry("relay")
    await _setup(hass, entry)

    with patch.object(
        WG4Gateway, "connected", new_callable=PropertyMock, return_value={SERIAL}
    ):
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=local.CONNECT_GRACE + 1)
        )
        await hass.async_block_till_done()

    assert not issue_registry.issues


@pytest.mark.usefixtures("mock_wg4_api")
async def test_issue_for_unexpected_certificate(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Test a repair issue tells that OJ's gateway is not trusted."""
    issue_id = f"gateway_untrusted_{ENTRY_ID}"
    entry = _entry("relay")
    await _setup(hass, entry)
    changed = _gateway(entry).on_upstream
    assert changed is not None

    changed(UpstreamStatus.UNTRUSTED)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {
        "hostname": "na-thermos.ojelectronics.com"
    }

    changed(UpstreamStatus.CONNECTED)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    # The issue does not outlive the gateway.
    changed(UpstreamStatus.UNTRUSTED)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.usefixtures("mock_wg4_api")
async def test_diagnostics(hass: HomeAssistant) -> None:
    """Test the diagnostics describe the gateway without what it stores."""
    entry = _entry("relay")
    await _setup(hass, entry)
    _gateway(entry).profiles[SERIAL] = PROFILE

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["gateway"] == {
        "mode": "relay",
        "connected": 0,
        "relayed": 0,
        "profiles": 1,
        "upstream": None,
        "upstream_fingerprint": None,
        "cloud_error": None,
        # The loads the cloud tells for these thermostats.
        "heating_load": {SERIAL: 1218, OTHER: 320},
        # The gateway did not count the usage of a thermostat.
        "energy_counted_today": {},
        # What happened on the gateway's connections; nothing yet.
        "history": [],
        "history_before_reload": [],
    }
    assert "user@example.com" not in str(diagnostics)
    assert PROFILE.to_dict()["support"] not in str(diagnostics)


@pytest.mark.usefixtures("mock_wg4_api")
async def test_diagnostics_keep_the_history_of_a_reload(hass: HomeAssistant) -> None:
    """Test the history before a reload still shows in the diagnostics.

    A reload is what a user tries first when a thermostat stops responding,
    and it starts a new gateway with an empty history.
    """
    entry = _entry("relay")
    await _setup(hass, entry)
    _gateway(entry)._event("Something went wrong")  # pylint: disable=protected-access

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    gateway = (await async_get_config_entry_diagnostics(hass, entry))["gateway"]
    assert not any("Something went wrong" in line for line in gateway["history"])
    assert len(gateway["history_before_reload"]) == 1
    assert gateway["history_before_reload"][0].endswith("Something went wrong")


def test_certificate_is_created_once(tmp_path: Path) -> None:
    """Test the gateway gets a certificate that only the owner can read."""
    directory = tmp_path / DOMAIN
    with patch(f"{MODULE}.local.server_ssl_context") as load:
        load_ssl_context(directory)

    certfile = directory / "gateway.crt"
    keyfile = directory / "gateway.key"
    load.assert_called_once_with(certfile, keyfile)
    assert certfile.read_text().startswith("-----BEGIN CERTIFICATE-----")
    assert keyfile.stat().st_mode & 0o777 == 0o600
    # The certificate can be loaded as the gateway's.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile, keyfile)

    created = certfile.read_bytes()
    with patch(f"{MODULE}.local.server_ssl_context"):
        load_ssl_context(directory)
    assert certfile.read_bytes() == created


async def test_dns_check(hass: HomeAssistant) -> None:
    """Test the check whether the gateway's name leads to Home Assistant."""
    assert await local.async_host_ip(hass) == "10.10.10.10"

    def resolves_to(address: str) -> AsyncMock:
        return AsyncMock(return_value=[(2, 1, 6, "", (address, 9533))])

    endpoint = WG4_NORTH_AMERICA
    with patch.object(hass.loop, "getaddrinfo", resolves_to("10.10.10.10")):
        assert await local.async_dns_points_here(hass, endpoint)
    with patch.object(hass.loop, "getaddrinfo", resolves_to("52.165.43.242")):
        assert not await local.async_dns_points_here(hass, endpoint)
    with patch.object(hass.loop, "getaddrinfo", AsyncMock(side_effect=OSError)):
        assert not await local.async_dns_points_here(hass, endpoint)

    # Without a known address the instructions show a question mark.
    with patch(f"{MODULE}.local.async_get_source_ip", side_effect=HomeAssistantError):
        assert await local.async_host_ip(hass) == "?"


async def test_dns_check_other_address(hass: HomeAssistant) -> None:
    """Test that a record may point at any address of Home Assistant.

    The gateway listens on all of them, so a record that points at a second
    address, such as one on the thermostats' own network, works too.
    """

    def adapter(name: str, address: str) -> dict[str, Any]:
        return {
            "name": name,
            "index": None,
            "enabled": True,
            "auto": True,
            "default": False,
            "ipv4": [{"address": address, "network_prefix": 24}],
            "ipv6": [],
        }

    adapters = [
        adapter("lo", "127.0.0.1"),
        adapter("eth0", "10.10.10.10"),
        adapter("eth1", "192.168.30.11"),
    ]

    def resolves_to(address: str) -> AsyncMock:
        return AsyncMock(return_value=[(2, 1, 6, "", (address, 9513))])

    endpoint = WD5_R1099
    with patch(f"{MODULE}.local.async_get_adapters", return_value=adapters):
        assert await local.async_host_ips(hass) == {"10.10.10.10", "192.168.30.11"}
        with patch.object(hass.loop, "getaddrinfo", resolves_to("192.168.30.11")):
            assert await local.async_dns_points_here(hass, endpoint)
        # The loopback address is no address the thermostats can reach.
        with patch.object(hass.loop, "getaddrinfo", resolves_to("127.0.0.1")):
            assert not await local.async_dns_points_here(hass, endpoint)
        with patch.object(hass.loop, "getaddrinfo", resolves_to("192.168.30.99")):
            assert not await local.async_dns_points_here(hass, endpoint)

    # Nor are the link-local address of an adapter without DHCP, or the
    # loopback address the source address falls back to without an IPv4.
    adapters.append(adapter("eth2", "169.254.10.20"))
    with (
        patch(f"{MODULE}.local.async_get_adapters", return_value=adapters),
        patch(f"{MODULE}.local.async_get_source_ip", return_value="127.0.0.1"),
    ):
        assert await local.async_host_ips(hass) == {"10.10.10.10", "192.168.30.11"}


@pytest.mark.parametrize("error", [HomeAssistantError, OSError])
async def test_dns_check_without_adapters(
    hass: HomeAssistant, error: type[Exception]
) -> None:
    """Test that the check falls back to the source address.

    A failure to list the adapters must not end the flow: the record is then
    checked against the address the instructions suggest, as before.
    """
    endpoint = WD5_R1099
    resolves_here = AsyncMock(return_value=[(2, 1, 6, "", ("10.10.10.10", 9513))])
    with (
        patch(f"{MODULE}.local.async_get_adapters", side_effect=error),
        patch.object(hass.loop, "getaddrinfo", resolves_here),
    ):
        assert await local.async_host_ips(hass) == {"10.10.10.10"}
        assert await local.async_dns_points_here(hass, endpoint)


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_to_relay(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, listener: AsyncMock
) -> None:
    """Test choosing the relay shows the DNS record, and warns if it is missing."""
    await _setup(hass, mock_config_entry)
    chosen = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "relay",
    }

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], chosen
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "gateway"
    assert result["description_placeholders"] == {
        "hostname": "na-thermos.ojelectronics.com",
        "ip": "10.10.10.10",
        "port": "9533",
    }

    # Home Assistant does not see the record: warn once, then go on.
    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=False):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "dns_not_detected"}
        listener.assert_not_awaited()

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options == chosen

    # The entry reloads, which starts the gateway.
    await hass.async_block_till_done()
    listener.assert_awaited_once()
    assert mock_config_entry.runtime_data.local.mode is GatewayMode.RELAY


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_to_local_needs_a_profile(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test local only is refused until a thermostat has been relayed."""
    await _setup(hass, mock_config_entry)
    chosen = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "local",
    }

    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=True):
        result = await hass.config_entries.options.async_init(
            mock_config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
        # The first screen says so, where another mode can be chosen.
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        assert result["errors"] == {"base": "no_profile"}

        # A relayed session stored a profile in the meantime.
        hass_storage[STORE_KEY] = _stored()
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
        # The other thermostat has no profile yet; that is a warning.
        assert result["errors"] == {"base": "profile_missing"}
        assert result["description_placeholders"] == {"thermostats": "SecondRoom"}
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
        assert result["step_id"] == "gateway"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options == chosen


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_back_to_cloud(hass: HomeAssistant) -> None:
    """Test leaving a local mode warns while the DNS record is still there."""
    entry = _entry("relay")
    await _setup(hass, entry)
    chosen = {
        "use_comfort_mode": True,
        "comfort_mode_duration": 60,
        "connection_mode": "cloud",
    }

    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        assert result["errors"] == {"base": "dns_still_local"}

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == chosen

    await hass.async_block_till_done()
    assert entry.runtime_data.local is None


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_back_to_cloud_without_the_record(
    hass: HomeAssistant,
) -> None:
    """Test leaving a local mode needs no confirmation once the record is gone."""
    entry = _entry("relay")
    await _setup(hass, entry)

    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "use_comfort_mode": False,
                "comfort_mode_duration": 240,
                "connection_mode": "cloud",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["connection_mode"] == "cloud"


@pytest.mark.usefixtures("mock_wd5_api")
async def test_options_flow_without_a_known_gateway(hass: HomeAssistant) -> None:
    """Test an account whose device gateway is not known has no connection mode."""
    mock_wd5_config_entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={**WD5_DATA, "customer_id": 111}
    )
    await _setup(hass, mock_wd5_config_entry)

    result = await hass.config_entries.options.async_init(
        mock_wd5_config_entry.entry_id
    )
    schema = result["data_schema"]
    assert schema is not None
    assert "connection_mode" not in {str(key) for key in schema.schema}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"use_comfort_mode": True, "comfort_mode_duration": 60}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_wd5_config_entry.options == {
        "use_comfort_mode": True,
        "comfort_mode_duration": 60,
    }


def _updates(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    """Return the bodies of the group updates sent to the cloud."""
    return [
        call[2]
        for call in aioclient_mock.mock_calls
        if call[1].path == "/api/Group/UpdateGroup"
    ]


async def test_wd5_local_only_refuses_what_only_the_cloud_sets(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a change the cloud would accept but never deliver is refused."""
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    thermostat = coordinator.data[WD5_SERIAL]
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]

    # Frost protection is a mode the gateway sets itself.
    await coordinator.async_set_regulation_mode(thermostat, REGULATION_FROST_PROTECTION)
    send.assert_awaited_once()
    with pytest.raises(OJMicrolineError, match="not connected"):
        await coordinator.async_set_vacation(
            thermostat, date(2026, 12, 1), date(2026, 12, 8), enabled=False
        )
    assert not _updates(mock_wd5_api)

    # The thermostat that never connected here still reaches the cloud.
    await coordinator.async_set_regulation_mode(
        coordinator.data[WD5_OTHER], REGULATION_FROST_PROTECTION
    )
    assert len(_updates(mock_wd5_api)) == 1


async def test_wd5_thermostat_actions_need_the_cloud(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test flashing and the mode of one thermostat need a cloud that reaches it.

    Both go through the cloud only, which would accept them for a thermostat
    on the gateway and never deliver them.
    """
    for path in ("UpdateThermostat", "FlashThermostat"):
        mock_wd5_api.post(
            f"{WD5_HOST}/api/Thermostat/{path}",
            json={"ErrorCode": 0},
            headers={"Content-Type": "application/json"},
        )
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    thermostat = coordinator.data[WD5_SERIAL]

    with pytest.raises(HomeAssistantError, match="not connected"):
        await coordinator.async_flash_thermostat(thermostat, 10)
    with pytest.raises(HomeAssistantError, match="not connected"):
        await coordinator.async_set_thermostat_mode(thermostat, REGULATION_MANUAL, 2000)
    assert _requests(mock_wd5_api, "/api/Thermostat/FlashThermostat") == 0
    assert _requests(mock_wd5_api, "/api/Thermostat/UpdateThermostat") == 0

    # The thermostat that never connected here still reaches the cloud.
    other = coordinator.data[WD5_OTHER]
    await coordinator.async_flash_thermostat(other, 10)
    await coordinator.async_set_thermostat_mode(other, REGULATION_MANUAL, 2000)
    assert _requests(mock_wd5_api, "/api/Thermostat/FlashThermostat") == 1
    updates = [
        call[2]
        for call in mock_wd5_api.mock_calls
        if call[1].path == "/api/Thermostat/UpdateThermostat"
    ]
    assert len(updates) == 1
    assert updates[0]["ThermostatID"] == WD5_OTHER
    assert updates[0]["SetThermostat"]["ManualModeSetpoint"] == 2000
    assert not _updates(mock_wd5_api)


async def test_wd5_group_change_starts_from_the_cloud(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a mode set on one thermostat does not spread over its group."""
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True, RegulationMode=REGULATION_COMFORT)
    # pylint: disable-next=protected-access
    _gateway(entry)._links[WD5_SERIAL].upstream = Mock()
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    thermostat = coordinator.data[WD5_SERIAL]
    assert thermostat.regulation_mode == REGULATION_COMFORT

    send = AsyncMock()
    _gateway(entry).set_schedule = send  # type: ignore[method-assign]
    await coordinator.async_set_schedule(thermostat, lambda schedule: schedule)
    group = _updates(mock_wd5_api)[-1]["SetGroup"]
    assert group["RegulationMode"] == REGULATION_SCHEDULE
    assert group["Schedule"] == thermostat.schedule
    # A relayed thermostat gets its schedule through the cloud, as its mode.
    send.assert_not_awaited()


async def test_wd5_local_only_schedule_goes_to_the_gateway(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test the schedule of a thermostat only the gateway reaches is sent there."""
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    thermostat = coordinator.data[WD5_SERIAL]
    send = AsyncMock()
    _gateway(entry).set_schedule = send  # type: ignore[method-assign]

    def edit(schedule: dict[str, Any]) -> dict[str, Any]:
        days = [dict(day, Events=list(day["Events"])) for day in schedule["Days"]]
        days[0]["Events"][0] = dict(days[0]["Events"][0], Temperature=2350)
        return {**schedule, "Days": days}

    await coordinator.async_change_schedule(thermostat, edit)
    send.assert_awaited_once()
    assert send.await_args is not None
    serial, schedule = send.await_args.args
    assert serial == WD5_SERIAL
    assert schedule["Days"][0]["Events"][0]["Temperature"] == 2350
    # Nothing went to the cloud, which does not reach the thermostat.
    assert not _updates(mock_wd5_api)


@pytest.mark.parametrize(
    ("error", "raised", "match"),
    [
        (OJMicrolineScheduleError("too warm"), ServiceValidationError, "too warm"),
        (OJMicrolineUnconfirmedError("late"), HomeAssistantError, "did not confirm"),
        (OJMicrolineError("refused"), HomeAssistantError, "refused"),
    ],
)
@pytest.mark.usefixtures("mock_wd5_api")
async def test_wd5_schedule_errors_of_the_gateway(
    hass: HomeAssistant,
    error: OJMicrolineError,
    raised: type[HomeAssistantError],
    match: str,
) -> None:
    """Test what the gateway raises is told as Home Assistant does."""
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    _gateway(entry).set_schedule = AsyncMock(side_effect=error)  # type: ignore[method-assign]

    with pytest.raises(raised, match=match):
        await coordinator.async_change_schedule(
            coordinator.data[WD5_SERIAL], lambda schedule: schedule
        )


@pytest.mark.usefixtures("mock_wg4_api")
async def test_comfort_is_left_where_only_the_gateway_reaches(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a new temperature is manual where the gateway cannot set comfort.

    That holds for a thermostat in comfort mode already, and in relay mode
    for one that is answered locally because OJ's gateway cannot be used.
    """
    hass_storage[STORE_KEY] = _stored()
    entry = _entry("local", use_comfort_mode=True)
    await _setup(hass, entry)
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True, RegulationMode=REGULATION_COMFORT)
    await _deliver(hass, entry)

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21},
        blocking=True,
    )
    send.assert_awaited_once_with(SERIAL, REGULATION_MANUAL, 2100)


@pytest.mark.usefixtures("mock_wg4_api")
async def test_relay_without_ojs_gateway_has_no_comfort(hass: HomeAssistant) -> None:
    """Test a thermostat answered locally in relay mode is set to manual."""
    entry = _entry("relay", use_comfort_mode=True)
    await _setup(hass, entry)
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True, RegulationMode=REGULATION_SCHEDULE)
    await _deliver(hass, entry)
    state = _state(hass, "climate.roomname")
    assert state.attributes["preset_modes"] == ["schedule", "manual"]

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21},
        blocking=True,
    )
    send.assert_awaited_once_with(SERIAL, REGULATION_MANUAL, 2100)


async def test_energy_usage_of_a_thermostat_elsewhere_in_local_mode(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_wg4_api: AiohttpClientMocker,
) -> None:
    """Test the cloud measures a thermostat that does not connect here."""
    hass_storage[STORE_KEY] = _stored()
    entry = _entry("local")
    await _setup(hass, entry)

    data = entry.runtime_data.data
    # The thermostat with a profile is on the gateway, and not in the cloud.
    assert data[SERIAL].energy is None
    assert data[OTHER].energy is not None
    assert _requests(mock_wg4_api, "/api/energyusage") > 0


@pytest.mark.usefixtures("mock_wg4_api")
async def test_back_on_the_cloud_forgets_what_was_stored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test the snapshot, with the email address, goes in cloud mode."""
    hass_storage[STORE_KEY] = _stored()
    await _setup(hass, _entry("cloud"))
    assert STORE_KEY not in hass_storage


@pytest.mark.usefixtures("mock_wg4_api")
async def test_one_gateway_per_port(hass: HomeAssistant) -> None:
    """Test a second account cannot run a gateway on the port of the first."""
    first = _entry("relay")
    await _setup(hass, first)
    second = MockConfigEntry(
        domain=DOMAIN, title="Second account", version=2, data=WG4_DATA
    )
    await _setup(hass, second)
    chosen = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "relay",
    }

    result = await hass.config_entries.options.async_init(second.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], chosen
    )
    assert result["errors"] == {"base": "port_in_use"}
    assert result["description_placeholders"] == {"entry": first.title}

    # One that was set to a local mode before does not start its gateway.
    third = MockConfigEntry(
        domain=DOMAIN, version=2, data=WG4_DATA, options={"connection_mode": "relay"}
    )
    third.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(third.entry_id)
    assert third.state is ConfigEntryState.SETUP_ERROR


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_keeps_the_mode_without_questions(
    hass: HomeAssistant,
) -> None:
    """Test a change of the comfort settings alone saves at once."""
    entry = _entry("relay")
    await _setup(hass, entry)
    chosen = {
        "use_comfort_mode": True,
        "comfort_mode_duration": 60,
        "connection_mode": "relay",
    }
    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], chosen
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == chosen


@pytest.mark.usefixtures("mock_wg4_api")
async def test_each_warning_is_shown_once(hass: HomeAssistant) -> None:
    """Test the warning about leaving does not skip the check of the record."""
    hass_storage_entry = _entry("local")
    await _setup(hass, hass_storage_entry)
    to_cloud = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "cloud",
    }
    to_relay = {**to_cloud, "connection_mode": "relay"}

    result = await hass.config_entries.options.async_init(hass_storage_entry.entry_id)
    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], to_cloud
        )
    assert result["errors"] == {"base": "dns_still_local"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], to_relay
    )
    assert result["step_id"] == "gateway"
    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=False):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {}
        )
    assert result["errors"] == {"base": "dns_not_detected"}


def test_damaged_certificate_is_replaced(tmp_path: Path) -> None:
    """Test a certificate that cannot be loaded is created anew."""
    directory = tmp_path / DOMAIN
    directory.mkdir()
    (directory / "gateway.crt").write_text("-----BEGIN CERTIFICATE-----\n")
    (directory / "gateway.key").write_text("")

    context = load_ssl_context(directory)

    assert isinstance(context, ssl.SSLContext)
    assert (directory / "gateway.crt").read_text().count("BEGIN CERTIFICATE") == 1
    assert (directory / "gateway.key").stat().st_size > 0


@pytest.mark.usefixtures("mock_wg4_api")
async def test_certificate_that_cannot_be_made_retries_setup(
    hass: HomeAssistant,
) -> None:
    """Test an unwritable configuration directory fails the setup for now."""
    entry = _entry("relay")
    entry.add_to_hass(hass)
    with patch(
        f"{MODULE}.local._load_ssl_context", side_effect=PermissionError("read-only")
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.usefixtures("mock_wg4_api")
async def test_local_client_uses_the_same_session(hass: HomeAssistant) -> None:
    """Test the client of the gateway's API takes over the HTTP session."""
    with patch(f"{MODULE}.api.async_create_clientsession") as create:
        await _setup(hass, _entry("relay"))
    create.assert_not_called()


@pytest.mark.usefixtures("mock_wd5_api")
async def test_thermostat_without_a_name_of_its_own(hass: HomeAssistant) -> None:
    """Test a thermostat with an empty name is named after its group.

    An OWD5 thermostat reported an empty name while the cloud named it, and
    its device became "Unnamed device".
    """
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    thermostat = entry.runtime_data.data[WD5_SERIAL]

    assert thermostat_name(replace(thermostat, name="")) == "Woonkamer"
    assert thermostat_name(replace(thermostat, name="", zone_name="")) == WD5_SERIAL
    assert thermostat_name(thermostat) == thermostat.name


@pytest.mark.usefixtures("mock_wd5_api")
async def test_known_thermostat_is_the_gateways_after_a_restart(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a thermostat that connected before does not reach the cloud.

    In local only that also holds after a restart, before the thermostat has
    connected again: a change through the cloud would be accepted and lost.
    """
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass_storage[STORE_KEY]["data"]["known"] == [WD5_SERIAL]
    coordinator = entry.runtime_data
    api = coordinator.local.api
    assert api.on_gateway(WD5_SERIAL)
    assert not api.cloud_reaches(WD5_SERIAL)
    assert api.cloud_reaches(WD5_OTHER)
    with pytest.raises(OJMicrolineError, match="not connected"):
        await coordinator.async_set_schedule(
            coordinator.data[WD5_SERIAL], lambda _schedule: {}
        )


@pytest.mark.usefixtures("mock_wg4_api")
async def test_store_of_another_account_is_left_behind(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test what was stored before a reconfigure to another account is not used."""
    stored = _stored()
    stored["data"].update(account="another account", known=[SERIAL])
    hass_storage[STORE_KEY] = stored
    entry = _entry("relay")
    entry.add_to_hass(hass)
    known = await local.async_profiles(hass, entry)
    assert known is not None
    assert known[0] == set()

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert not _gateway(entry).profiles
    assert not entry.runtime_data.local.api.known
    # What is stored from now on is this account's.
    assert await hass.config_entries.async_unload(entry.entry_id)
    saved = hass_storage[STORE_KEY]["data"]
    assert saved["account"] != "another account"
    assert saved["profiles"] == {}


def test_account_is_the_same_with_its_defaults_written_out() -> None:
    """Test a reconfigure that fills in the defaults keeps what was stored.

    An entry from before a setting existed leaves it out. The form of a
    reconfigure writes its default, which is the same account.
    """
    account = local._account  # pylint: disable=protected-access

    assert account(WG4_DATA) == account(
        {**WG4_DATA, "application": 2, "host": "mythermostat.info"}
    )
    assert account(WD5_DATA) == account(
        {**WD5_DATA, "customer_id": 99, "host": "ocd5.azurewebsites.net"}
    )
    # Another user, and another brand with its own gateway, are not.
    assert account(WG4_DATA) != account({**WG4_DATA, "username": "other@example.com"})
    assert account(WD5_DATA) != account({**WD5_DATA, "customer_id": 3})


@pytest.mark.usefixtures("mock_wg4_api")
async def test_brand_without_a_gateway_forgets_what_was_stored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a reconfigure to a brand without a local gateway leaves nothing."""
    hass_storage[STORE_KEY] = _stored()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        # Danfoss LX, whose device gateway is not known.
        data={**WG4_DATA, "application": 4},
        options={"connection_mode": "relay"},
        entry_id=ENTRY_ID,
    )
    await _setup(hass, entry)

    assert entry.runtime_data.local is None
    assert STORE_KEY not in hass_storage


async def test_wd5_group_change_fetches_the_cloud_first(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a change of a group starts from what the cloud knows now.

    The body replaces every setting of the group. With a gateway the cloud
    does not push, so the last answer can be minutes old: a change made in
    the app since would be undone.
    """
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    # pylint: disable-next=protected-access
    _gateway(entry)._links[WD5_SERIAL].upstream = Mock()
    await _deliver(hass, entry)
    coordinator = entry.runtime_data

    # Someone changes the manual temperature in the app, switches to the
    # manual mode and edits the schedule.
    changed = json.loads(load_fixture("wd5_group.json"))
    for group in changed["GroupContents"]:
        for thermostat in filter(None, group["Thermostats"]):
            thermostat["ManualModeSetpoint"] = 1234
            thermostat["RegulationMode"] = REGULATION_MANUAL
            thermostat["Schedule"]["EditedInTheApp"] = True
    mock_wd5_api.clear_requests()
    mock_wd5_api.post(
        f"{WD5_HOST}/api/UserProfile/SignIn",
        json={"SessionId": "f00b4r", "ErrorCode": 0},
        headers=JSON,
    )
    mock_wd5_api.get(f"{WD5_HOST}/api/Group/GroupContents", json=changed, headers=JSON)
    mock_wd5_api.post(
        f"{WD5_HOST}/api/Group/UpdateGroup", json={"ErrorCode": 0}, headers=JSON
    )

    # A change of the schedule is made to the schedule of that moment.
    await coordinator.async_set_schedule(
        coordinator.data[WD5_SERIAL], lambda schedule: {**schedule, "Edited": True}
    )

    assert _requests(mock_wd5_api, "/api/Group/GroupContents") == 1
    group = _updates(mock_wd5_api)[-1]["SetGroup"]
    assert group["ManualModeSetpoint"] == 1234
    assert group["Schedule"]["EditedInTheApp"] is True
    assert group["Schedule"]["Edited"] is True

    # A vacation in the future keeps the mode of that moment as well.
    assert coordinator.data[WD5_SERIAL].regulation_mode == REGULATION_SCHEDULE
    await coordinator.async_set_vacation(
        coordinator.data[WD5_SERIAL], date(2099, 1, 1), date(2099, 1, 8), enabled=True
    )
    assert _requests(mock_wd5_api, "/api/Group/GroupContents") == 2
    assert _updates(mock_wd5_api)[-1]["SetGroup"]["RegulationMode"] == REGULATION_MANUAL


async def test_wd5_group_change_goes_on_without_a_readable_answer(
    hass: HomeAssistant, mock_wd5_api: AiohttpClientMocker
) -> None:
    """Test a cloud that answers without thermostats still takes a change.

    The change then starts from what the cloud said last. Only a cloud that
    cannot be reached leaves the change to the gateway.
    """
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    _report(entry, WD5_SERIAL, Online=True)
    # pylint: disable-next=protected-access
    _gateway(entry)._links[WD5_SERIAL].upstream = Mock()
    await _deliver(hass, entry)
    coordinator = entry.runtime_data
    send = AsyncMock()
    _gateway(entry).set_mode = send  # type: ignore[method-assign]

    mock_wd5_api.clear_requests()
    mock_wd5_api.post(
        f"{WD5_HOST}/api/UserProfile/SignIn",
        json={"SessionId": "f00b4r", "ErrorCode": 0},
        headers=JSON,
    )
    mock_wd5_api.get(
        f"{WD5_HOST}/api/Group/GroupContents", json={"ErrorCode": 1}, headers=JSON
    )
    mock_wd5_api.post(
        f"{WD5_HOST}/api/Group/UpdateGroup", json={"ErrorCode": 0}, headers=JSON
    )

    await coordinator.async_set_regulation_mode(
        coordinator.data[WD5_SERIAL], REGULATION_MANUAL, 2100
    )

    group = _updates(mock_wd5_api)[-1]["SetGroup"]
    assert group["RegulationMode"] == REGULATION_MANUAL
    assert group["ManualModeSetpoint"] == 2100
    send.assert_not_awaited()


@pytest.mark.usefixtures("mock_wd5_api")
async def test_polls_often_until_every_thermostat_is_on_the_gateway(
    hass: HomeAssistant,
) -> None:
    """Test a thermostat that is served by the cloud is not left for minutes.

    Only the thermostats on the gateway report for themselves.
    """
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    coordinator = entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)

    _report(entry, WD5_SERIAL, Online=True)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)

    _report(entry, WD5_OTHER, Online=True)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=PUSH_UPDATE_INTERVAL)

    # A thermostat that leaves the gateway is the cloud's from then on,
    # which is asked at once and not at the poll that was planned.
    _report(entry, WD5_OTHER, Online=False)
    with patch.object(coordinator, "async_request_refresh", AsyncMock()) as refresh:
        await _deliver(hass, entry)
    refresh.assert_awaited_once()
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)

    # An account that comes back empty is a cloud to ask again soon.
    _report(entry, WD5_OTHER, Online=True)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=PUSH_UPDATE_INTERVAL)
    coordinator._async_set_gateway_interval({})  # pylint: disable=protected-access
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)


@pytest.mark.usefixtures("mock_wg4_api")
async def test_options_flow_keeps_a_field_that_was_emptied(
    hass: HomeAssistant,
) -> None:
    """Test a comfort temperature that was cleared does not come back.

    The form is shown again after a warning, with what was just entered.
    """
    entry = _entry("local", comfort_temperature=21.0)
    await _setup(hass, entry)
    without = {
        "use_comfort_mode": False,
        "comfort_mode_duration": 240,
        "connection_mode": "cloud",
    }

    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"]
    assert schema is not None
    assert _suggested_comfort_temperature(schema) == 21.0
    with patch(f"{MODULE}.config_flow.async_dns_points_here", return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], without
        )
        assert result["errors"] == {"base": "dns_still_local"}
        schema = result["data_schema"]
        assert schema is not None
        assert _suggested_comfort_temperature(schema) is None

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], without
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "comfort_temperature" not in entry.options


def _suggested_comfort_temperature(schema: Any) -> float | None:
    """Return the comfort temperature a form of the options suggests."""
    key = next(key for key in schema.schema if key == "comfort_temperature")
    suggested: float | None = (key.description or {}).get("suggested_value")
    return suggested


async def test_energy_price_survives_a_report_of_the_thermostat(
    hass: HomeAssistant, mock_wg4_api: AiohttpClientMocker
) -> None:
    """Test a new price is not replaced by the one of the stored snapshot.

    A thermostat does not report the price, so a report builds on what the
    gateway's API remembers of the cloud.
    """
    mock_wg4_api.post(
        f"{WG4_HOST}/api/thermostat", json={"Success": True}, headers=JSON
    )
    entry = _entry("relay")
    await _setup(hass, entry)
    _report(entry, SERIAL, Online=True)
    await _deliver(hass, entry)
    coordinator = entry.runtime_data

    await coordinator.async_set_energy_price(coordinator.data[SERIAL], 0.31)
    assert coordinator.data[SERIAL].energy_price == 0.31

    _report(entry, SERIAL, Temperature=2100)
    await _deliver(hass, entry)
    assert coordinator.data[SERIAL].energy_price == 0.31


async def test_comfort_becomes_manual_when_the_cloud_cannot_be_reached(
    hass: HomeAssistant,
    mock_wg4_api: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a relayed WG4 thermostat still takes a new temperature.

    The comfort mode needs the cloud. When the cloud cannot be reached, the
    gateway sets a manual temperature; a change the cloud refuses stays an
    error.
    """
    entry = _entry("relay", use_comfort_mode=True)
    await _setup(hass, entry)
    send = AsyncMock()
    gateway = _gateway(entry)
    gateway.set_mode = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True)
    # pylint: disable-next=protected-access
    gateway._links[SERIAL].upstream = Mock()
    await _deliver(hass, entry)

    coordinator = entry.runtime_data

    def on_schedule() -> None:
        """Put the thermostat on its schedule, where a temperature is a comfort one."""
        coordinator.async_set_updated_data(
            {
                **coordinator.data,
                SERIAL: replace(
                    coordinator.data[SERIAL], regulation_mode=REGULATION_SCHEDULE
                ),
            }
        )

    on_schedule()
    mock_wg4_api.clear_requests()
    mock_wg4_api.post(f"{WG4_HOST}/api/thermostat", exc=aiohttp.ClientError())
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 21},
        blocking=True,
    )
    # The cloud was asked for the comfort mode first.
    assert _requests(mock_wg4_api, "/api/thermostat") == 1
    send.assert_awaited_once_with(SERIAL, REGULATION_MANUAL, 2100)
    # A manual temperature does not end by itself, so the log tells.
    assert "gets a manual temperature in place of a comfort one" in caplog.text

    # Back on the schedule, a new temperature is a comfort one again.
    on_schedule()
    mock_wg4_api.clear_requests()
    mock_wg4_api.post(f"{WG4_HOST}/api/thermostat", status=400)
    with pytest.raises(HomeAssistantError, match="HTTP 400"):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: "climate.roomname", ATTR_TEMPERATURE: 22},
            blocking=True,
        )
    send.assert_awaited_once()


async def test_wd5_comfort_that_the_thermostat_does_not_confirm_stays_an_error(
    hass: HomeAssistant,
    mock_wd5_api: AiohttpClientMocker,  # noqa: ARG001 # pylint: disable=unused-argument
) -> None:
    """Test a thermostat that does not answer is not sent a manual temperature.

    The gateway sets the comfort mode of a WD5 thermostat itself. A command
    that timed out may still arrive, and a second one would overrule it.
    """
    entry = _wd5_entry("relay", use_comfort_mode=True)
    await _setup(hass, entry)
    send = AsyncMock(side_effect=OJMicrolineTimeoutError("No acknowledgement."))
    _gateway(entry).set_mode = send  # type: ignore[method-assign]
    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: "climate.woonkamer", ATTR_TEMPERATURE: 21},
            blocking=True,
        )
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.args[1] == REGULATION_COMFORT


@pytest.mark.usefixtures("mock_wd5_api")
async def test_temperature_is_unknown_until_the_thermostat_measured_it(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Test a thermostat on the gateway does not show what the cloud measured.

    The cloud does not hear from a thermostat in local only. A tester saw
    the temperature sensors drop to 0 after every restart, until the
    thermostat reported its first measurement.
    """
    # The thermostat connected before the restart, so it is the gateway's
    # from the start: its sensors have to be there without a measurement.
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {"known": [WD5_SERIAL]},
    }
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    registry = er.async_get(hass)
    room = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{WD5_SERIAL}_temperature_room"
    )
    floor = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{WD5_SERIAL}_temperature_floor"
    )
    assert room is not None
    assert floor is not None
    assert _state(hass, room).state == STATE_UNAVAILABLE

    _report(entry, WD5_SERIAL, Online=True)
    await _deliver(hass, entry)
    assert _state(hass, room).state == STATE_UNKNOWN
    assert _state(hass, floor).state == STATE_UNKNOWN
    assert _state(hass, "climate.woonkamer").attributes["current_temperature"] is None

    _report(entry, WD5_SERIAL, RoomTemperature=2150, FloorTemperature=2300)
    await _deliver(hass, entry)
    assert _state(hass, room).state == "21.5"
    assert _state(hass, floor).state == "23.0"
    assert _state(hass, "climate.woonkamer").attributes["current_temperature"] in {
        21.5,
        22.3,
        23.0,
    }


def test_replaced_key_is_only_readable_for_the_owner(tmp_path: Path) -> None:
    """Test a key file that was there does not keep wider permissions."""
    directory = tmp_path / DOMAIN
    directory.mkdir()
    (directory / "gateway.crt").write_text("-----BEGIN CERTIFICATE-----\n")
    keyfile = directory / "gateway.key"
    keyfile.write_text("")
    keyfile.chmod(0o644)

    load_ssl_context(directory)

    assert keyfile.stat().st_mode & 0o777 == 0o600


# What a floor of 4010 W uses in a minute, in kWh.
MINUTE = 4010 * 60 / 3_600_000
NOON = datetime(2026, 11, 22, 12, tzinfo=UTC)


async def _statistics(
    hass: HomeAssistant, serial: str
) -> list[tuple[datetime, float, float]]:
    """Return the energy statistics of a thermostat: start, kWh and sum per hour."""
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    statistic_id = f"{DOMAIN}:energy_{serial}"
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (
            dt_util.utc_from_timestamp(row["start"]),
            float(row["state"] or 0.0),
            float(row["sum"] or 0.0),
        )
        for row in rows.get(statistic_id, [])
    ]


@pytest.mark.usefixtures("mock_wd5_api")
async def test_local_only_counts_the_energy_usage(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the usage of a thermostat that only the gateway hears is counted.

    The cloud counts the minutes of heating times the load, from the reports
    it gets. In local only it gets none, so the gateway counts them.
    """
    freezer.move_to(NOON + timedelta(minutes=30))
    # The thermostat connected before, so the cloud does not hear it.
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {"known": [WD5_SERIAL]},
    }
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    coordinator = entry.runtime_data

    # Until the thermostat tells its load, there is nothing to count.
    _report(entry, WD5_SERIAL, Online=True, Heating=True)
    await coordinator.async_refresh()
    assert coordinator.data[WD5_SERIAL].energy is None
    assert _state(hass, "sensor.woonkamer_energy_usage").state == STATE_UNKNOWN

    _report(entry, WD5_SERIAL, LoadWatts=4010)
    for _ in range(2):
        freezer.tick(60)
        _report(entry, WD5_SERIAL, RoomTemperature=2098, Heating=True)
    # The sensor follows the reports; it does not wait for the next poll.
    await _deliver(hass, entry)

    assert coordinator.data[WD5_SERIAL].energy == [round(2 * MINUTE, 4)]
    assert _state(hass, "sensor.woonkamer_energy_usage").state == "0.1337"
    # The thermostat that never connected is still measured by the cloud.
    assert coordinator.data[WD5_OTHER].energy == [81.1356]
    assert await _statistics(hass, WD5_SERIAL) == [(NOON, 0.1337, 0.1337)]

    # The hour that was written last is written again with what came after.
    freezer.tick(60)
    _report(entry, WD5_SERIAL, Heating=True)
    # In the next hour the floor is off: an hour with nothing used.
    freezer.move_to(NOON + timedelta(hours=1, seconds=30))
    _report(entry, WD5_SERIAL, Heating=False)
    coordinator.energy.schedule_import_counted(coordinator.data[WD5_SERIAL])
    assert await _statistics(hass, WD5_SERIAL) == [
        (NOON, 0.2005, 0.2005),
        (NOON + timedelta(hours=1), 0.0, 0.2005),
    ]

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["gateway"]["energy_counted_today"] == {WD5_SERIAL: 0.2005}

    # What was counted is kept, by the hour.
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[STORE_KEY]["data"]["usage"] == {
        WD5_SERIAL: {
            str(int(NOON.timestamp())): pytest.approx(3 * MINUTE, abs=1e-5),
            str(int(NOON.timestamp()) + 3600): 0.0,
        }
    }


@pytest.mark.usefixtures("mock_wd5_api")
async def test_relay_adds_what_the_cloud_did_not_count(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Test what a thermostat used while OJ was away is added to the cloud's.

    The cloud counts the reports that OJ's gateway gets. While that gateway
    is unreachable the thermostat is answered here, and counted here.
    """
    freezer.move_to(NOON + timedelta(minutes=30))
    entry = _wd5_entry("relay")
    await _setup(hass, entry)
    coordinator = entry.runtime_data
    assert coordinator.data[WD5_SERIAL].energy == [81.1356]

    # The thermostat connects, and OJ's gateway does not answer.
    _report(entry, WD5_SERIAL, Online=True, LoadWatts=4010)
    _report(entry, WD5_SERIAL, Heating=True)
    await coordinator.async_refresh()
    # The cloud is not asked about a thermostat it does not hear; what it
    # told last stays until it can be asked again.
    assert coordinator.data[WD5_SERIAL].energy == [81.1356]

    # OJ's gateway is back, and gets the reports again.
    _gateway(entry)._links[WD5_SERIAL] = Mock(upstream=object())  # pylint: disable=protected-access
    coordinator._energy_next.clear()  # pylint: disable=protected-access
    await coordinator.async_refresh()
    assert coordinator.data[WD5_SERIAL].energy == [round(81.1356 + MINUTE, 4)]
    # The statistics are written in the background; let that finish.
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.usefixtures("mock_wd5_api")
async def test_counted_usage_survives_a_restart(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test what the gateway counted is stored, and read again at a start."""
    freezer.move_to(NOON + timedelta(minutes=30))
    hour = int(NOON.timestamp())
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {
            "known": [WD5_SERIAL],
            "usage": {
                # This hour, an hour that is too long ago to matter, and
                # what a damaged file could hold.
                WD5_SERIAL: {
                    str(hour): 1.5,
                    str(hour - 9 * 86400): 2.0,
                    "soon": 1.0,
                    str(hour - 3600): "a lot",
                },
                WD5_OTHER: "damaged",
            },
        },
    }
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    coordinator = entry.runtime_data

    # The thermostat has not connected yet, and its usage of today is there.
    assert coordinator.data[WD5_SERIAL].energy == [1.5]

    # The next report is added to it, and is written a while later.
    _report(entry, WD5_SERIAL, Online=True, LoadWatts=4010)
    _report(entry, WD5_SERIAL, Heating=True)
    freezer.tick(60)
    _report(entry, WD5_SERIAL, Heating=True)
    freezer.tick(local.USAGE_SAVE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[STORE_KEY]["data"]["usage"] == {
        WD5_SERIAL: {str(hour): pytest.approx(1.5 + 2 * MINUTE, abs=1e-5)}
    }


@pytest.mark.usefixtures("mock_wd5_api")
async def test_heating_load_can_be_set(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the usage is counted with the load of the user, where one is set.

    The load a thermostat knows was entered at its installation; a power
    meter showed the heating to draw a few percent less.
    """
    freezer.move_to(NOON + timedelta(minutes=30))
    hass_storage[STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": STORE_KEY,
        "data": {"known": [WD5_SERIAL]},
    }
    entry = _wd5_entry("local")
    await _setup(hass, entry)
    load = "number.woonkamer_heating_load"

    # The load is not known until the thermostat tells it, and then it is
    # the thermostat's own.
    assert _state(hass, load).state == STATE_UNKNOWN
    _report(entry, WD5_SERIAL, Online=True, LoadWatts=4010, Heating=True)
    await _deliver(hass, entry)
    assert _state(hass, load).state == "4010"

    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: load, ATTR_VALUE: 3900},
        blocking=True,
    )
    assert _state(hass, load).state == "3900"
    freezer.tick(60)
    _report(entry, WD5_SERIAL, Heating=True)
    await _deliver(hass, entry)
    # A minute with the load of the thermostat, and one with the user's.
    counted = entry.runtime_data.data[WD5_SERIAL].energy
    assert counted == [round(MINUTE + 3900 * 60 / 3_600_000, 4)]

    # It is kept, and counted with again after a restart.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[STORE_KEY]["data"]["loads"] == {WD5_SERIAL: 3900}
    assert _state(hass, load).state == "3900"

    # Setting 0 returns to the load of the thermostat, once it told it again.
    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: load, ATTR_VALUE: 0},
        blocking=True,
    )
    assert _state(hass, load).state == STATE_UNKNOWN
    _report(entry, WD5_SERIAL, Online=True, LoadWatts=4010)
    await _deliver(hass, entry)
    assert _state(hass, load).state == "4010"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[STORE_KEY]["data"]["loads"] == {}


@pytest.mark.usefixtures("mock_wg4_api")
async def test_heating_load_is_for_a_local_connection(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the load is only offered where the gateway counts with it."""
    await _setup(hass, mock_config_entry)
    assert hass.states.get("number.roomname_heating_load") is None

    # With a gateway it is there, for a WG4 thermostat with the load the
    # cloud tells; what a damaged file holds is left out.
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    hass_storage[STORE_KEY] = _stored()
    hass_storage[STORE_KEY]["data"]["loads"] = {SERIAL: 1100, OTHER: "many", "x": -5}
    entry = _entry("relay")
    await _setup(hass, entry)
    assert _state(hass, "number.roomname_heating_load").state == "1100"
    assert _state(hass, "number.secondroom_heating_load").state == "320"
    assert local._loads("damaged") == {}  # pylint: disable=protected-access


def _schedule_call(
    hass: HomeAssistant, entity_id: str = "climate.roomname", **data: Any
) -> Any:
    """Call the action that sets the schedule, on Sunday and Monday by default."""
    return hass.services.async_call(
        DOMAIN,
        "set_schedule",
        {
            ATTR_ENTITY_ID: entity_id,
            "days": ["sunday", "monday"],
            "events": [
                {"time": "06:00", "temperature": 21.5},
                {"time": "22:30", "temperature": 17},
            ],
            **data,
        },
        blocking=True,
    )


@pytest.mark.usefixtures("mock_wg4_api")
async def test_wg4_schedule_sensor(hass: HomeAssistant) -> None:
    """Test a WG4 thermostat shows the schedule of the cloud, then its own."""
    entry = _entry("local")
    await _setup(hass, entry)

    state = _state(hass, "sensor.roomname_schedule")
    assert state.attributes["series"] == "wg4"
    assert state.attributes["min_temperature"] == 5
    assert state.attributes["max_temperature"] == 40
    assert state.attributes["monday"] == [
        {"time": "06:00", "temperature": 32.22},
        {"time": "23:00", "temperature": 23.33},
    ]

    # The thermostat reports its own schedule through the gateway.
    days = [
        {
            "WeekDayGrpNo": number,
            "Events": [
                {
                    "ScheduleType": 0,
                    "Clock": "07:15:00",
                    "TempFloor": 2050,
                    "Active": True,
                }
            ],
        }
        for number in range(1, 8)
    ]
    _report(entry, SERIAL, Online=True, Schedules=days)
    await _deliver(hass, entry)
    state = _state(hass, "sensor.roomname_schedule")
    assert state.attributes["sunday"] == [{"time": "07:15", "temperature": 20.5}]
    assert state.state == "20.5"

    # It is the thermostat's own schedule, not known while it is offline;
    # in local only, the cloud does not hear from it either.
    _report(entry, SERIAL, Online=False)
    await _deliver(hass, entry)
    assert _state(hass, "sensor.roomname_schedule").state == STATE_UNAVAILABLE


async def test_wg4_schedule_sensor_without_a_schedule_in_the_cloud(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test the sensor exists for a schedule that only the thermostat reports."""
    groups = json.loads(load_fixture("wg4_group.json"))
    for group in groups["Groups"]:
        for item in group["Thermostats"]:
            item.pop("Schedules", None)
    aioclient_mock.post(
        f"{WG4_HOST}/api/authenticate/user",
        json={"SessionId": "f00b4r", "ErrorCode": 0},
        headers=JSON,
    )
    aioclient_mock.get(f"{WG4_HOST}/api/thermostats", json=groups, headers=JSON)
    aioclient_mock.get(
        f"{WG4_HOST}/api/energyusage",
        text=load_fixture("wg4_energy.json"),
        headers=JSON,
    )
    entry = _entry("relay")
    await _setup(hass, entry)
    assert "monday" not in _state(hass, "sensor.roomname_schedule").attributes

    days = [
        {
            "WeekDayGrpNo": number,
            "Events": [
                {
                    "ScheduleType": 0,
                    "Clock": "07:15:00",
                    "TempFloor": 2050,
                    "Active": True,
                }
            ],
        }
        for number in range(1, 8)
    ]
    _report(entry, SERIAL, Online=True, Schedules=days)
    await _deliver(hass, entry)
    state = _state(hass, "sensor.roomname_schedule")
    assert state.attributes["monday"] == [{"time": "07:15", "temperature": 20.5}]


async def test_wg4_set_schedule_goes_to_the_gateway(
    hass: HomeAssistant, mock_wg4_api: AiohttpClientMocker
) -> None:
    """Test a new schedule goes to the thermostat, in 1/100 °C and day numbers."""
    entry = _entry("relay")
    await _setup(hass, entry)
    send = AsyncMock()
    _gateway(entry).set_schedule = send  # type: ignore[method-assign]
    _report(entry, SERIAL, Online=True)
    await _deliver(hass, entry)
    requests = len(mock_wg4_api.mock_calls)

    await _schedule_call(hass)
    send.assert_awaited_once_with(
        SERIAL, frozenset({0, 6}), [(6 * 3600, 2150), (22 * 3600 + 1800, 1700)]
    )
    assert len(mock_wg4_api.mock_calls) == requests

    # What does not fit the rules of the thermostat is refused before it is sent.
    send.reset_mock()
    for events, error in (
        ([{"time": "06:00", "temperature": 45}], "between 5 and 40"),
        ([{"time": "06:10", "temperature": 20}], "quarter of an hour"),
        (
            [
                {"time": "22:00", "temperature": 20},
                {"time": "01:00", "temperature": 17},
            ],
            "in order",
        ),
    ):
        with pytest.raises(ServiceValidationError, match=error):
            await _schedule_call(hass, events=events)
    send.assert_not_awaited()

    # A schedule that was accepted but not confirmed says so.
    send.side_effect = OJMicrolineUnconfirmedError("not confirmed")
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _schedule_call(hass)
    send.side_effect = OJMicrolineError("The thermostat refused the command.")
    with pytest.raises(HomeAssistantError, match="refused"):
        await _schedule_call(hass)

    # A thermostat that is not connected cannot take a schedule.
    send.reset_mock()
    with pytest.raises(ServiceValidationError, match="connected to Home Assistant"):
        await _schedule_call(hass, "climate.secondroom")
    send.assert_not_awaited()


@pytest.mark.usefixtures("mock_wg4_api")
async def test_wg4_schedule_needs_the_local_connection(hass: HomeAssistant) -> None:
    """Test the schedule of a WG4 thermostat in cloud mode can be seen, not set."""
    await _setup(hass, _entry("cloud"))
    assert _state(hass, "sensor.roomname_schedule").attributes["series"] == "wg4"
    with pytest.raises(ServiceValidationError, match="local connection"):
        await _schedule_call(hass)
