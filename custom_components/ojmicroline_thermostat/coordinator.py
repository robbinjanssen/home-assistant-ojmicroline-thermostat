"""OJMicroline Thermostat platform configuration."""

import asyncio
import logging
from dataclasses import replace
from datetime import date, time, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ojmicroline_thermostat import (
    WD5API,
    WG4API,
    GatewayMode,
    OJMicrolineAuthError,
    OJMicrolineError,
    OJMicrolineResultsError,
    OJMicrolineScheduleError,
    OJMicrolineUnauthorizedError,
    OJMicrolineUnconfirmedError,
    Thermostat,
    WD5LocalAPI,
    WG4LocalAPI,
)
from ojmicroline_thermostat.const import (
    COMFORT_DURATION,
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    REGULATION_VACATION,
)
from ojmicroline_thermostat.ojmicroline import SessionOJMicrolineAPI

from .api import (
    api_from_config_entry_data,
    async_fetch_thermostats,
    oj_microline_from_api,
)
from .const import (
    API_TIMEOUT,
    CONF_CONNECTION_MODE,
    CONNECTION_CLOUD,
    DOMAIN,
    ENERGY_RETRY_INTERVAL,
    ENERGY_UPDATE_INTERVAL,
    PUSH_ACTION_UPDATE,
    PUSH_UPDATE_INTERVAL,
    REFRESH_COOLDOWN,
    UPDATE_INTERVAL,
)
from .energy import EnergyStatistics
from .helpers import format_wd5, format_wd5_date
from .local import LocalGateway, async_forget, endpoint_for, local_entries_on_port
from .push import WD5PushClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Why a change through the cloud cannot be made for a thermostat on the gateway.
NOT_RELAYED = (
    "This change goes through the cloud, which the thermostat is not connected "
    "to: it is connected to Home Assistant only."
)

type OJMicrolineConfigEntry = ConfigEntry["OJMicrolineDataUpdateCoordinator"]
# Returns what a change of a group sets, given the group as the cloud knows
# it at that moment.
type GroupChanges = Callable[[Thermostat], dict[str, Any]]
# Returns the new schedule of a group, given the schedule it has now.
type ScheduleEdit = Callable[[dict[str, Any]], dict[str, Any]]


def device_in_account(device: dr.DeviceEntry, data: dict[str, Thermostat]) -> bool:
    """Return whether the device belongs to a thermostat in the account data."""
    return any(
        domain == DOMAIN and serial_number in data
        for domain, serial_number in device.identifiers
    )


class OJMicrolineDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Thermostat]]):
    """Define an object to fetch data."""

    config_entry: OJMicrolineConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Class to manage fetching OJ Microline data.

        Args:
        ----
            hass: The HomeAssistant instance.
            entry: The ConfigEntry containing the user input.

        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=True
            ),
        )
        model_api = api_from_config_entry_data(entry.data)
        self._model_api = model_api
        # When to fetch the energy usage of each thermostat again (monotonic).
        self._energy_next: dict[str, float] = {}
        self.wd5_api: WD5API | None = (
            model_api if isinstance(model_api, WD5API) else None
        )
        self.wg4_api: WG4API | None = (
            model_api if isinstance(model_api, WG4API) else None
        )
        # One HTTP session for the client of the cloud and, with a local
        # gateway, the client that replaces it.
        self._session = async_create_clientsession(hass)
        self.api = oj_microline_from_api(model_api, hass, self._session)
        self.energy = EnergyStatistics(hass, self)
        self._unsubscribe_push: Callable[[], None] | None = None
        # The local gateway of a WG4-series or WD5-series account in a local
        # connection mode; it is started in _async_setup.
        self.local: LocalGateway | None = None

    async def _async_setup(self) -> None:
        """Start the local gateway, if the account uses a local connection mode.

        The thermostats then report to the gateway in Home Assistant, and the
        cloud API is only asked for what a thermostat does not report itself.

        Raises
        ------
            UpdateFailed: The gateway cannot listen; the setup is retried.
            ConfigEntryError: Another account runs a gateway on the same port.

        """
        mode = self.config_entry.options.get(CONF_CONNECTION_MODE, CONNECTION_CLOUD)
        cloud = self.wg4_api or self.wd5_api
        endpoint = endpoint_for(self.config_entry.data)
        if cloud is None:
            return
        if endpoint is None or mode == CONNECTION_CLOUD:
            # What a local mode stored, the email address among it, goes:
            # also after a reconfigure to a brand that has no local gateway.
            await async_forget(self.hass, self.config_entry.entry_id)
            return
        for other in local_entries_on_port(
            self.hass, endpoint.port, self.config_entry.entry_id
        ):
            if (
                other.state is ConfigEntryState.LOADED
                and other.runtime_data.local is not None
            ):
                msg = (
                    f"The account {other.title} already runs the local gateway on "
                    f"port {endpoint.port}; only one account can."
                )
                raise ConfigEntryError(msg)
        local = LocalGateway(
            self.hass, self.config_entry, cloud, endpoint, GatewayMode(mode)
        )
        try:
            api = await local.async_start()
        except OJMicrolineError as error:
            raise UpdateFailed(str(error)) from error
        self.config_entry.async_on_unload(local.async_stop)
        self.local = local
        self._model_api = api
        self.api = oj_microline_from_api(api, self.hass, self._session)

    async def _async_update_data(self) -> dict[str, Thermostat]:
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.

        Returns
        -------
            An object containing the serial number as a key, and
            the resource as a value.

        Raises
        ------
            ConfigEntryAuthFailed: An invalid config was ued.
            UpdateFailed: An error occurred when updating the data.

        """
        try:
            thermostats = await self._async_fetch_thermostats()

        except OJMicrolineAuthError as error:
            raise ConfigEntryAuthFailed from error

        except OJMicrolineError as error:
            raise UpdateFailed(error) from error

        data = {resource.serial_number: resource for resource in thermostats}
        self._async_remove_stale_devices(data)
        self._async_set_gateway_interval(data)
        return data

    @callback
    def _async_set_gateway_interval(self, data: dict[str, Thermostat]) -> bool:
        """Poll as often as the thermostats that are not on the gateway need.

        A thermostat on the gateway reports for itself. One that is served by
        the cloud, because it never connected here or has not yet, only
        changes through polling while a gateway runs.

        Returns
        -------
            Whether polling became more frequent, so the poll that is
            planned comes too late.

        """
        if self.local is None or self._unsubscribe_push is None:
            return False
        api = self.local.api
        # An account without thermostats is a cloud that has to be asked again.
        on_gateway = bool(data) and all(api.on_gateway(serial) for serial in data)
        interval = timedelta(
            seconds=PUSH_UPDATE_INTERVAL if on_gateway else UPDATE_INTERVAL
        )
        sooner = self.update_interval is None or interval < self.update_interval
        self.update_interval = interval
        return sooner

    @callback
    def _async_remove_stale_devices(self, data: dict[str, Thermostat]) -> None:
        """Remove the devices of thermostats that are no longer in the account.

        Args:
        ----
            data: The thermostats in the account, by serial number.

        """
        # An empty account is more likely a hiccup of the API than every
        # thermostat removed; keep the devices and their entity settings.
        if not data:
            return
        device_registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(
            device_registry, self.config_entry.entry_id
        ):
            if not device_in_account(device, data):
                _LOGGER.debug("Removing %s, no longer in the account", device.name)
                device_registry.async_remove_device(device.id)

    async def _async_with_session[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """Log in and run the call, logging in again once if the session expired.

        The API can invalidate a session before it is due to expire, after
        which requests fail with HTTP 401 until a new session is created.

        With a local gateway the session belongs to the cloud API of the
        account: logging in through the gateway's API does nothing.
        """
        api = self._model_api if self.local is None else self.local.api.cloud
        await api.login()
        try:
            return await call()
        except OJMicrolineUnauthorizedError:
            _LOGGER.debug("The OJ Microline API rejected the session, logging in again")
            api.invalidate_session()
            await api.login()
            return await call()

    def _async_cloud_measures(
        self, local: LocalGateway, thermostat: Thermostat
    ) -> bool:
        """Return whether the cloud can be asked for a thermostat's energy usage.

        Only a thermostat that reaches the cloud reports its usage there: one
        that is relayed, or one that is not on the gateway at all.
        """
        return local.api.cloud_error is None and local.api.cloud_reaches(
            thermostat.serial_number
        )

    @callback
    def _async_count_here(self, local: LocalGateway, thermostat: Thermostat) -> None:
        """Set the energy usage of a thermostat that only the gateway hears.

        In local only the cloud never hears such a thermostat: what the
        gateway counted from its reports is all of its usage. With the relay
        the cloud is asked again as soon as it can be, and what the gateway
        counted meanwhile is added to its answer then.
        """
        serial_number = thermostat.serial_number
        if local.mode is not GatewayMode.LOCAL or not local.api.on_gateway(
            serial_number
        ):
            return
        today = self.energy.counted_here(thermostat, dt_util.now().date())
        if today is None:
            # Nothing was counted: its load is not known, or it has not
            # reported yet.
            return
        thermostat.energy = [round(sum(today), 4)]
        now = monotonic()
        if now >= self._energy_next.get(serial_number, 0):
            self._energy_next[serial_number] = now + ENERGY_UPDATE_INTERVAL
            self.energy.schedule_import_counted(thermostat)

    async def _async_fetch_thermostats(self) -> list[Thermostat]:
        """Fetch the thermostats, reusing recent energy usage where possible.

        The library fetches energy usage for every thermostat on every poll,
        which is one extra request per thermostat. Energy usage changes
        slowly, so only refresh it every ENERGY_UPDATE_INTERVAL.
        """
        api = self._model_api
        local = self.local
        if local is not None:
            async with asyncio.timeout(API_TIMEOUT):
                thermostats = await self.api.get_thermostats()
            if isinstance(local.api.cloud_error, OJMicrolineAuthError):
                # The thermostats on the gateway keep working meanwhile.
                self.config_entry.async_start_reauth(self.hass)
            measured = []
            for thermostat in thermostats:
                if self._async_cloud_measures(local, thermostat):
                    measured.append(thermostat)
                    continue
                # Without the cloud there is no new energy usage, unless the
                # gateway counts it.
                previous = (self.data or {}).get(thermostat.serial_number)
                thermostat.energy = None if previous is None else previous.energy
                self._async_count_here(local, thermostat)
        elif not isinstance(api, SessionOJMicrolineAPI):
            async with asyncio.timeout(API_TIMEOUT):
                return await self.api.get_thermostats()
        else:
            async with asyncio.timeout(API_TIMEOUT):
                thermostats = await self._async_with_session(
                    lambda: async_fetch_thermostats(api)
                )
            measured = thermostats

        now = monotonic()
        for thermostat in measured:
            serial_number = thermostat.serial_number
            previous = (self.data or {}).get(serial_number)
            if previous is not None and now < self._energy_next.get(serial_number, 0):
                thermostat.energy = previous.energy
                continue
            # Today's usage per local hour, which is also imported into
            # the energy statistics. (For WD5-series thermostats, the
            # library's own request uses the UTC date, so it shows
            # yesterday's total until 02:00.) Each request has its own
            # timeout, so a hanging one does not fail the whole update.
            try:
                async with asyncio.timeout(API_TIMEOUT):
                    today = await self.energy.async_today(thermostat)
            except (OJMicrolineError, TimeoutError) as error:
                # A rejected password stops the update, unless the thermostats
                # are on the local gateway: those must keep working.
                if isinstance(error, OJMicrolineAuthError) and self.local is None:
                    raise
                # Keep the thermostat data; only the energy usage is stale.
                _LOGGER.debug(
                    "Could not fetch energy usage of %s: %r", serial_number, error
                )
                thermostat.energy = None if previous is None else previous.energy
                self._energy_next[serial_number] = now + ENERGY_RETRY_INTERVAL
                continue
            thermostat.energy = [round(sum(today), 4)]
            self._energy_next[serial_number] = now + ENERGY_UPDATE_INTERVAL
            self.energy.schedule_import(thermostat, today)
        return thermostats

    @callback
    def async_start_push(self, entry: ConfigEntry) -> None:
        """Start receiving push updates, if the thermostat series supports them.

        WD5 uses the notification hub in push.py. Other series use the
        library's subscription, which long-polls in a background task and
        retries failures itself. Either way the work is tied to the config
        entry: it is stopped when the entry unloads, so reloading or
        removing the entry never leaks a subscription.

        With a local gateway the thermostats report to the gateway, also for
        WD5: the hub would tell that a thermostat is offline when it is only
        away from the cloud.
        """
        if self.wd5_api is not None and self.local is None:
            WD5PushClient(
                self.hass,
                async_get_clientsession(self.hass),
                self.wd5_api,
                self._async_handle_push_message,
                self._async_handle_push_connection,
            ).start(entry)
            return

        if not self._model_api.supports_notifications:
            return
        if self._unsubscribe_push is not None:
            return
        try:
            self._unsubscribe_push = self.api.subscribe(
                self._async_handle_push_thermostat
            )
        except OJMicrolineError as err:
            _LOGGER.warning("Push updates unavailable, polling instead: %s", err)
            return
        entry.async_on_unload(self.async_stop_push)
        self.update_interval = timedelta(seconds=PUSH_UPDATE_INTERVAL)
        self._async_set_gateway_interval(self.data or {})

    @callback
    def async_stop_push(self) -> None:
        """Stop the library's push subscription, if any."""
        unsubscribe, self._unsubscribe_push = self._unsubscribe_push, None
        if unsubscribe is not None:
            unsubscribe()
            self.update_interval = timedelta(seconds=UPDATE_INTERVAL)

    @callback
    def _async_handle_push_thermostat(self, thermostat: Thermostat) -> None:
        """Merge a thermostat pushed by the library into the coordinator data.

        The library delivers every thermostat when it (re)subscribes and a
        single thermostat for each change afterwards.
        """
        if not self.data:
            return
        current = self.data.get(thermostat.serial_number)
        if current is None:
            # Added thermostat; polling picks it up.
            self.hass.async_create_task(self.async_request_refresh())
            return
        _LOGGER.debug("Push update received for %s", thermostat.serial_number)
        # Pushed data has no energy usage; keep the polled value.
        thermostat.energy = current.energy
        if self.local is not None:
            # Unless the gateway counts it: this report may have added to it.
            self._async_count_here(self.local, thermostat)
        data = dict(self.data)
        data[thermostat.serial_number] = thermostat
        # Unlike async_set_updated_data this keeps the polling schedule.
        self.data = data
        self.async_update_listeners()
        if self._async_set_gateway_interval(data):
            # A thermostat left the gateway: from now on the cloud tells
            # about it, and the poll that was planned is minutes away.
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _async_handle_push_connection(self, connected: bool) -> None:  # noqa: FBT001
        # Polling is still needed for energy usage and as a fallback, but
        # can be much less frequent while push updates are coming in.
        seconds = PUSH_UPDATE_INTERVAL if connected else UPDATE_INTERVAL
        self.update_interval = timedelta(seconds=seconds)
        if connected:
            # Catch up on anything missed while disconnected.
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _async_handle_push_message(self, message: dict[str, Any]) -> None:
        _LOGGER.debug(
            "Push message received: %s",
            {
                key: len(value)
                for key, value in message.items()
                if isinstance(value, list)
            },
        )
        if not self.data:
            return

        data = dict(self.data)
        changed = False
        # Group changes (mode, setpoints, schedule) apply to every thermostat
        # in the group; fetch everything again rather than guessing.
        needs_refresh = bool(message.get("Groups"))

        for item in message.get("ThermostatRealTimes") or []:
            current = data.get(item.get("SerialNumber"))
            if current is None:
                continue
            data[current.serial_number] = replace(
                current,
                online=item.get("Online", current.online),
                heating=item.get("Heating", current.heating),
                temperature_room=item.get("RoomTemperature", current.temperature_room),
                temperature_floor=item.get(
                    "FloorTemperature", current.temperature_floor
                ),
                sensor_mode=item.get("SensorAppl", current.sensor_mode),
            )
            changed = True

        for item in message.get("Thermostats") or []:
            current = data.get(item.get("SerialNumber"))
            if current is None or item.get("Action") != PUSH_ACTION_UPDATE:
                # Added or removed thermostat.
                needs_refresh = True
                continue
            try:
                thermostat = Thermostat.from_wd5_json(item)
            except KeyError, TypeError, ValueError:
                needs_refresh = True
                continue
            thermostat.energy = current.energy
            data[current.serial_number] = thermostat
            changed = True

        if changed:
            # Unlike async_set_updated_data this keeps the polling schedule,
            # so energy usage keeps being refreshed.
            self.data = data
            self.async_update_listeners()
        if needs_refresh:
            self.hass.async_create_task(self.async_request_refresh())

    async def async_set_vacation(
        self,
        thermostat: Thermostat,
        start: date,
        end: date,
        *,
        enabled: bool,
    ) -> None:
        """Set the vacation period of a thermostat's group, and enable or disable it.

        Mirrors the vacation screen of the OJ Microline and SWATT apps: the
        vacation runs from 00:00 on the start date until 00:00 on the end date.
        If an enabled vacation has already begun, vacation mode is activated
        right away. When vacation mode is left (disabled, or moved to the
        future), the thermostat returns to schedule or manual mode, whichever
        was used last.

        Args:
        ----
            thermostat: The thermostat whose group to update.
            start: The first day of the vacation.
            end: The day normal regulation resumes.
            enabled: Whether the vacation is enabled.

        Raises:
        ------
            OJMicrolineError: The API refused the update.

        """

        def changes(group: Thermostat) -> dict[str, Any]:
            regulation_mode = group.regulation_mode
            if enabled and dt_util.start_of_local_day(start) <= dt_util.now():
                regulation_mode = REGULATION_VACATION
            elif regulation_mode == REGULATION_VACATION:
                regulation_mode = (
                    REGULATION_SCHEDULE
                    if group.last_primary_mode_is_auto
                    else REGULATION_MANUAL
                )
            return {
                "RegulationMode": regulation_mode,
                "VacationEnabled": enabled,
                "VacationBeginDay": format_wd5_date(start),
                "VacationEndDay": format_wd5_date(end),
            }

        await self._async_update_group(thermostat, changes)

    async def async_change_vacation(
        self,
        thermostat: Thermostat,
        start: date,
        end: date,
        *,
        enabled: bool,
    ) -> None:
        """Validate and apply a vacation change requested by the user.

        Raises
        ------
            ServiceValidationError: The dates are not valid.
            HomeAssistantError: The API refused the update.

        """
        if self.wd5_api is None:
            msg = "Vacation can only be set on WD5-series thermostats."
            raise ServiceValidationError(msg)
        if end <= start:
            msg = "The vacation end date must be after the start date."
            raise ServiceValidationError(msg)
        if enabled and end <= dt_util.now().date():
            msg = "The vacation end date must be in the future."
            raise ServiceValidationError(msg)
        try:
            await self.async_set_vacation(thermostat, start, end, enabled=enabled)
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error
        await self.async_request_delayed_refresh()

    def _async_thermostat_api(self, thermostat: Thermostat, what: str) -> WD5API:
        """Return the cloud API for a change of one WD5-series thermostat.

        Raises
        ------
            ServiceValidationError: The thermostat is not a WD5-series one.
            HomeAssistantError: Only the local gateway reaches the thermostat.

        """
        api = self.wd5_api
        if api is None:
            msg = f"{what} can only be done on WD5-series thermostats."
            raise ServiceValidationError(msg)
        if self.local is not None and not self.local.api.cloud_reaches(
            thermostat.serial_number
        ):
            # The cloud would accept the request, which then never arrives.
            raise HomeAssistantError(NOT_RELAYED)
        return api

    async def async_set_thermostat_mode(
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None,
        duration: int | None = None,
    ) -> None:
        """Set the mode of one thermostat through the cloud (WD5 series).

        Unlike a preset, this leaves the other thermostats of the group alone,
        until the next change of the group sets them all again.

        Raises
        ------
            ServiceValidationError: The thermostat is not a WD5-series one.
            HomeAssistantError: The API refused the update, or only the local
                gateway reaches the thermostat.

        """
        api = self._async_thermostat_api(
            thermostat, "Setting the mode of one thermostat"
        )
        if self.local is not None:
            # The request sends the name and vacation of the thermostat along,
            # so it starts from what the cloud knows now (see
            # _async_update_group).
            try:
                await self.local.api.refresh()
            except OJMicrolineResultsError as error:
                _LOGGER.debug(
                    "Changing a thermostat from the last known settings: %s", error
                )
            thermostat = self._async_group_view(thermostat)
        try:
            await self._async_with_session(
                lambda: api.set_thermostat_regulation_mode(
                    thermostat,
                    regulation_mode,
                    temperature,
                    duration or COMFORT_DURATION,
                )
            )
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error
        await self.async_request_delayed_refresh()

    async def async_flash_thermostat(
        self, thermostat: Thermostat, seconds: int
    ) -> None:
        """Make a thermostat flash through the cloud (WD5 series).

        Raises
        ------
            ServiceValidationError: The thermostat is not a WD5-series one.
            HomeAssistantError: The API refused the request, or only the local
                gateway reaches the thermostat.

        """
        api = self._async_thermostat_api(thermostat, "Flashing")
        try:
            await self._async_with_session(
                lambda: api.flash_thermostat(thermostat, seconds)
            )
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error

    async def async_change_schedule(
        self, thermostat: Thermostat, edit: ScheduleEdit
    ) -> None:
        """Apply a schedule change requested by the user.

        Raises
        ------
            ServiceValidationError: The thermostat has no schedule, or the
                schedule does not fit the rules of the thermostat.
            HomeAssistantError: The API or the thermostat refused the update,
                or the thermostat did not confirm that it kept it.

        """
        if self.wd5_api is None:
            msg = "The schedule can only be set on WD5-series thermostats."
            raise ServiceValidationError(msg)
        try:
            await self.async_set_schedule(thermostat, edit)
        except OJMicrolineScheduleError as error:
            raise ServiceValidationError(str(error)) from error
        except OJMicrolineUnconfirmedError as error:
            msg = (
                "The thermostat accepted the schedule, but did not confirm that "
                "it kept it. Check its schedule before trying again."
            )
            raise HomeAssistantError(msg) from error
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error
        await self.async_request_delayed_refresh()

    async def async_change_wg4_schedule(
        self,
        thermostat: Thermostat,
        days: list[int],
        events: list[tuple[time, float]],
    ) -> None:
        """Change some days of a WG4 thermostat's schedule, through the gateway.

        Only the local connection can change the schedule of a WG4
        thermostat: how the cloud would take one is not known. The thermostat
        reports the schedule it took over through the gateway, so the
        coordinator data follows by itself.

        Args:
        ----
            thermostat: The thermostat.
            days: The days to change, 0 for Monday to 6 for Sunday.
            events: The events of each of those days: time and temperature
                in °C.

        Raises:
        ------
            ServiceValidationError: There is no local connection, or the
                events do not fit the rules of the thermostat.
            HomeAssistantError: The thermostat did not take the schedule over,
                or did not confirm that it kept it.

        """
        api = None if self.local is None else self.local.api
        if not isinstance(api, WG4LocalAPI):
            msg = (
                "The schedule of a WG4 thermostat can only be changed through "
                "the local connection."
            )
            raise ServiceValidationError(msg)
        if not api.can_set_schedule(thermostat.serial_number):
            msg = (
                "The schedule can only be changed while the thermostat is "
                "connected to Home Assistant."
            )
            raise ServiceValidationError(msg)
        try:
            await api.set_schedule(
                thermostat,
                days,
                [(moment, round(temperature * 100)) for moment, temperature in events],
            )
        except OJMicrolineScheduleError as error:
            raise ServiceValidationError(str(error)) from error
        except OJMicrolineUnconfirmedError as error:
            msg = (
                "The thermostat accepted the schedule, but did not confirm that "
                "it kept it. Check its schedule before trying again."
            )
            raise HomeAssistantError(msg) from error
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error

    async def async_request_delayed_refresh(self) -> None:
        """Refresh shortly after a change; the API returns stale data right away.

        Push updates normally arrive first; this is the fallback.
        """
        await asyncio.sleep(2)
        await self.async_request_refresh()

    async def async_set_schedule(
        self, thermostat: Thermostat, edit: ScheduleEdit
    ) -> None:
        """Change the weekly schedule of a thermostat's group.

        Through the cloud, the schedule of the whole group changes, as in the
        vendor's app. A thermostat that only the local gateway reaches gets
        the schedule from the gateway instead, and only that thermostat: the
        library decides which way, as it does for a mode.

        Args:
        ----
            thermostat: The thermostat whose group to update.
            edit: Returns the new schedule, given the one the group has now.
                Through the cloud with a local gateway that is the schedule
                the cloud holds at that moment, which can be newer than the
                thermostat's here. Through the gateway it is the schedule the
                thermostat reported.

        Raises:
        ------
            OJMicrolineScheduleError: The schedule does not fit the rules of
                the thermostat.
            OJMicrolineUnconfirmedError: The thermostat accepted the schedule
                from the gateway, but did not confirm that it kept it.
            OJMicrolineError: The API or the thermostat refused the update,
                or neither the cloud nor the gateway reaches the thermostat.

        """

        def changes(group: Thermostat) -> dict[str, Any]:
            return {"Schedule": edit(group.schedule or thermostat.schedule or {})}

        async def through_cloud() -> None:
            await self._async_update_group(thermostat, changes, exclude_vacation=True)

        api = None if self.local is None else self.local.api
        if not isinstance(api, WD5LocalAPI):
            await through_cloud()
            return
        if not api.can_set_schedule(thermostat.serial_number):
            msg = (
                "The schedule cannot be changed: the thermostat is not connected "
                "to Home Assistant, and the cloud does not reach it."
            )
            raise OJMicrolineError(msg)
        await api.set_schedule(
            thermostat, edit(thermostat.schedule or {}), through_cloud=through_cloud
        )

    async def async_fetch_energy(
        self, thermostat: Thermostat, view_type: int, day: date, history: int
    ) -> Any:
        """Fetch the raw energy usage response (WD5 series only).

        Args:
        ----
            thermostat: The thermostat.
            view_type: The API's view type (2 = days, 4 = months in the apps).
            day: The reference date sent to the API.
            history: The API's history parameter.

        """
        api = self.wd5_api
        if api is None:
            msg = "Energy usage history is only supported on WD5-series thermostats."
            raise OJMicrolineError(msg)
        return await self._async_with_session(
            lambda: api.request(
                api.get_energy_usage_path,
                method="POST",
                # pylint: disable-next=protected-access
                params={"sessionid": api._session_id},  # noqa: SLF001
                body={
                    **api.get_thermostats_params(),
                    "ThermostatID": thermostat.serial_number,
                    "ViewType": view_type,
                    "DateTime": day.isoformat(),
                    "History": history,
                },
            )
        )

    async def async_fetch_wg4_energy(
        self, thermostat: Thermostat, view: str, day: str, history: int
    ) -> list[float]:
        """Fetch energy usage, newest first (WG4 series only).

        See WG4API.fetch_energy_usage for the arguments.
        """
        api = self.wg4_api
        if api is None:
            msg = "This is only supported on WG4-series thermostats."
            raise OJMicrolineError(msg)
        return await self._async_with_session(
            lambda: api.fetch_energy_usage(thermostat, view, day, history)
        )

    async def async_set_energy_price(
        self, thermostat: Thermostat, price: float
    ) -> None:
        """Set the price per kWh that the app uses (WG4 series only).

        The new price is applied to the coordinator data right away.

        Raises
        ------
            OJMicrolineError: The API refused the update.

        """
        api = self.wg4_api
        if api is None:
            msg = "This is only supported on WG4-series thermostats."
            raise OJMicrolineError(msg)
        # With a gateway its API remembers the price, or the next report of
        # the thermostat would show the old one.
        local = self.local
        setter: WG4API | WG4LocalAPI = api
        if local is not None and isinstance(local.api, WG4LocalAPI):
            setter = local.api
        await self._async_with_session(
            lambda: setter.set_energy_price(thermostat, price)
        )
        self.async_set_updated_data(
            {
                **self.data,
                thermostat.serial_number: replace(
                    thermostat, energy_price=round(price, 2)
                ),
            }
        )

    async def async_set_regulation_mode(
        self,
        thermostat: Thermostat,
        regulation_mode: int,
        temperature: int | None = None,
        duration: int | None = None,
    ) -> None:
        """Set the regulation mode (preset) and optionally the temperature.

        Raises
        ------
            OJMicrolineError: The API refused the update.

        """
        duration = duration or COMFORT_DURATION
        if self.wd5_api is None:
            await self.api.set_regulation_mode(
                thermostat, regulation_mode, temperature, duration
            )
            return

        async def update_group() -> None:
            await self._async_update_group(
                thermostat,
                regulation_mode=regulation_mode,
                temperature=temperature,
                duration=duration,
            )

        if self.local is None:
            await update_group()
            return
        # The library knows whether the cloud or the gateway sets the mode,
        # and lets the gateway step in when the cloud cannot be reached. A
        # mode in the cloud is a change of the group, which is made here.
        await self.local.api.set_regulation_mode(
            thermostat,
            regulation_mode,
            temperature,
            duration,
            through_cloud=update_group,
        )

    def _async_group_view(self, thermostat: Thermostat) -> Thermostat:
        """Return a thermostat as the cloud knows it, for a change of its group.

        A mode the gateway set on one thermostat is that thermostat's alone.
        Starting from it, a change of the group would set it for the whole
        group.
        """
        if self.local is None:
            return thermostat
        return self.local.api.cloud_thermostat(thermostat.serial_number) or thermostat

    async def _async_update_group(  # noqa: PLR0913 # pylint: disable=too-many-arguments
        self,
        thermostat: Thermostat,
        changes: GroupChanges | None = None,
        *,
        regulation_mode: int | None = None,
        temperature: int | None = None,
        duration: int = COMFORT_DURATION,
        exclude_vacation: bool = False,
    ) -> None:
        """Update settings of a thermostat's group (WD5 series only).

        The API replaces all group settings at once, so the thermostat's current
        settings are sent along with the changes. Date/times are sent back as
        the wall clock times the API returned (see helpers.py), except for the
        comfort/boost end time when that mode is being set.

        The changes are asked for once the settings of the group are known:
        with a local gateway those are fetched first, and a change that was
        worked out before that would bring back what the fetch replaced.
        """
        api = self.wd5_api
        if api is None:
            msg = "This is only supported on WD5-series thermostats."
            raise OJMicrolineError(msg)
        if self.local is not None:
            if not self.local.api.cloud_reaches(thermostat.serial_number):
                # The cloud would accept the change, which then never arrives.
                raise OJMicrolineError(NOT_RELAYED)
            # The body replaces every setting of the group, so it starts from
            # what the cloud knows now: without the cloud's own push, the
            # last answer can be minutes old.
            try:
                await self.local.api.refresh()
            except OJMicrolineResultsError as error:
                # The cloud answers, though not with thermostats that can be
                # read. That is no reason to refuse the change: what the
                # cloud said last has to do.
                _LOGGER.debug(
                    "Changing a group from the last known settings: %s", error
                )
        thermostat = self._async_group_view(thermostat)

        body = api.update_regulation_mode_body(
            thermostat,
            thermostat.regulation_mode if regulation_mode is None else regulation_mode,
            temperature,
            duration,
        )
        group = body["SetGroup"]
        group.update(
            ExcludeVacationData=exclude_vacation,
            VacationBeginDay=format_wd5(thermostat.vacation_begin_time),
            VacationEndDay=format_wd5(thermostat.vacation_end_time),
        )
        if regulation_mode != REGULATION_COMFORT:
            group["ComfortEndTime"] = format_wd5(thermostat.comfort_end_time)
        if regulation_mode != REGULATION_BOOST:
            group["BoostEndTime"] = format_wd5(thermostat.boost_end_time)
        if changes is not None:
            group.update(changes(thermostat))

        response = await self._async_with_session(
            lambda: api.request(
                api.update_regulation_mode_path,
                method="POST",
                # pylint: disable-next=protected-access
                params={"sessionid": api._session_id},  # noqa: SLF001
                body=body,
            )
        )
        if not api.parse_update_regulation_mode_response(response):
            msg = "Unable to update the thermostat group."
            raise OJMicrolineError(msg)
