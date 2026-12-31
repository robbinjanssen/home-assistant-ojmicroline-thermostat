"""Climate sensors for OJMicroline."""

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import probatio
from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import (
    PRESET_BOOST,
    PRESET_COMFORT,
    PRESET_ECO,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import DeviceInfo

from ojmicroline_thermostat import OJMicrolineError, cloud_unreachable
from ojmicroline_thermostat.const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    REGULATION_ECO,
    REGULATION_FROST_PROTECTION,
    REGULATION_MANUAL,
    REGULATION_SCHEDULE,
    REGULATION_VACATION,
)

from .const import (
    ATTR_DAYS,
    ATTR_END_DATE,
    ATTR_EVENTS,
    ATTR_PRESET,
    ATTR_SECONDS,
    ATTR_START_DATE,
    ATTR_TIME,
    CONF_COMFORT_MODE_DURATION,
    CONF_COMFORT_TEMPERATURE,
    CONF_USE_COMFORT_MODE,
    DOMAIN,
    MANUFACTURER,
    PRESET_FROST_PROTECTION,
    PRESET_MANUAL,
    PRESET_SCHEDULE,
    PRESET_VACATION,
    SERVICE_CANCEL_VACATION,
    SERVICE_FLASH_THERMOSTAT,
    SERVICE_SET_SCHEDULE,
    SERVICE_SET_THERMOSTAT_MODE,
    SERVICE_SET_VACATION,
)
from .helpers import (
    current_temperature,
    is_wd5,
    is_wg5,
    target_temperature,
    thermostat_name,
    wd5_date,
)
from .models import OJMicrolineEntity
from .schedule import SLOTS, WEEKDAYS, ScheduleError, set_days

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from ojmicroline_thermostat import Thermostat

    from .coordinator import OJMicrolineConfigEntry, OJMicrolineDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

VENDOR_TO_HA_STATE = {
    REGULATION_SCHEDULE: PRESET_SCHEDULE,
    REGULATION_COMFORT: PRESET_COMFORT,
    REGULATION_MANUAL: PRESET_MANUAL,
    REGULATION_VACATION: PRESET_VACATION,
    REGULATION_FROST_PROTECTION: PRESET_FROST_PROTECTION,
    REGULATION_BOOST: PRESET_BOOST,
    REGULATION_ECO: PRESET_ECO,
}
HA_TO_VENDOR_STATE = {v: k for k, v in VENDOR_TO_HA_STATE.items()}


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: OJMicrolineConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Load all OJMicroline Thermostat devices.

    Args:
    ----
        _hass: The HomeAssistant instance.
        entry: The ConfigEntry containing the user input.
        async_add_entities: The callback to provide the created entities to.

    """
    coordinator = entry.runtime_data
    entities = []
    for idx in coordinator.data:
        entities.append(  # noqa: PERF401
            OJMicrolineThermostat(
                coordinator=coordinator, idx=idx, options=entry.options
            )
        )
    async_add_entities(entities)

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_SET_VACATION,
        {
            probatio.Required(ATTR_START_DATE): cv.date,
            probatio.Required(ATTR_END_DATE): cv.date,
        },
        "async_set_vacation",
    )
    platform.async_register_entity_service(
        SERVICE_CANCEL_VACATION, {}, "async_cancel_vacation"
    )
    platform.async_register_entity_service(
        SERVICE_FLASH_THERMOSTAT,
        {
            probatio.Optional(ATTR_SECONDS, default=10): probatio.All(
                probatio.Coerce(int), probatio.Range(min=1, max=60)
            )
        },
        "async_flash_thermostat",
    )
    platform.async_register_entity_service(
        SERVICE_SET_THERMOSTAT_MODE,
        {
            probatio.Required(ATTR_PRESET): probatio.In(
                sorted(set(HA_TO_VENDOR_STATE) - {PRESET_VACATION})
            ),
            probatio.Optional(ATTR_TEMPERATURE): probatio.All(
                probatio.Coerce(float), probatio.Range(min=5, max=40)
            ),
        },
        "async_set_thermostat_mode",
    )
    platform.async_register_entity_service(
        SERVICE_SET_SCHEDULE,
        {
            probatio.Required(ATTR_DAYS): probatio.All(
                cv.ensure_list, [probatio.In(WEEKDAYS)], probatio.Length(min=1)
            ),
            probatio.Required(ATTR_EVENTS): probatio.All(
                cv.ensure_list,
                [
                    probatio.Schema(
                        {
                            probatio.Required(ATTR_TIME): cv.time,
                            probatio.Required(ATTR_TEMPERATURE): probatio.Coerce(float),
                        }
                    )
                ],
                probatio.Length(min=1, max=SLOTS),
            ),
        },
        "async_set_schedule",
    )


class OJMicrolineThermostat(OJMicrolineEntity, ClimateEntity):
    """OJMicrolineThermostat climate."""

    _attr_hvac_mode = HVACMode.HEAT
    _attr_supported_features = (
        ClimateEntityFeature.PRESET_MODE | ClimateEntityFeature.TARGET_TEMPERATURE
    )
    # Home Assistant 2026.11 reads the native_ names and stops reading the old
    # ones in 2027.11; older versions only read the old ones. A class that
    # provides both gets no deprecation warning. Drop the old names
    # (_attr_temperature_unit, current_temperature, target_temperature) once
    # the minimum version is 2026.11.
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_name = None
    _attr_translation_key = "ojthermostat"

    options: Mapping[str, Any]

    def __init__(
        self,
        coordinator: OJMicrolineDataUpdateCoordinator,
        idx: str,
        options: Mapping[str, Any],
    ) -> None:
        """Initialise the entity.

        Args:
        ----
            coordinator: The data coordinator updating the models.
            idx: The identifier for this entity.
            options: The options provided by the user.

        """
        super().__init__(coordinator, idx)
        self.options = options
        self._attr_hvac_modes = [HVACMode.HEAT]
        self._attr_unique_id = self.idx

    @property
    def device_info(self) -> DeviceInfo:
        """Set up the device information for this thermostat.

        Returns
        -------
            The device identifiers to make sure the entity is attached
            to the correct device.

        """
        return DeviceInfo(
            identifiers={(DOMAIN, self.idx)},
            manufacturer=MANUFACTURER,
            name=thermostat_name(self.thermostat),
            sw_version=self.thermostat.software_version,
            model=self.thermostat.model,
        )

    @property
    def preset_modes(self) -> list[str] | None:
        """Return a list of available preset modes.

        Returns
        -------
            A list of supported preset modes in string format.

        """
        return [
            VENDOR_TO_HA_STATE[mode]
            for mode in self.thermostat.supported_regulation_modes
        ]

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode, e.g., schedule, manual.

        Returns
        -------
            The preset mode in a string format.

        """
        return VENDOR_TO_HA_STATE.get(self.thermostat.regulation_mode)  # type: ignore[return-value]

    @property
    def native_current_temperature(self) -> float | None:
        """Return current temperature.

        Returns
        -------
            The current temperature in degrees Celsius; None while the
            thermostat is offline or has not measured one yet.

        """
        if not self.thermostat.online:
            return None
        measured = current_temperature(self.thermostat)
        return None if measured is None else measured / 100

    current_temperature = native_current_temperature

    @property
    def native_target_temperature(self) -> float:
        """Return target temperature.

        Returns
        -------
            The target temperature in degrees Celsius.

        """
        return target_temperature(self.thermostat) / 100

    target_temperature = native_target_temperature

    @property
    def max_temp(self) -> float:
        """Return max temperature.

        Returns
        -------
            The max temperature in a float format.

        """
        return self.thermostat.max_temperature / 100

    @property
    def min_temp(self) -> float:
        """Return min temperature.

        Returns
        -------
            The min temperature in a float format.

        """
        return self.thermostat.min_temperature / 100

    @property
    def available(self) -> bool:
        """Return whether the thermostat can be set.

        With a local connection a change does not reach a thermostat that is
        offline. The cloud accepts one for a thermostat that it calls offline,
        and that was reported to wake the thermostat (issue #523).
        """
        return super().available and (
            self.thermostat.online or self.coordinator.local is None
        )

    @property
    def hvac_action(self) -> HVACAction | None:
        """Indicates whether the thermostat is currently heating.

        Returns
        -------
            The HVACAction; None while the thermostat is offline, because
            what it reported last is not what it does now.

        """
        thermostat = self.thermostat
        if not thermostat.online:
            return None
        return HVACAction.HEATING if thermostat.heating else HVACAction.IDLE

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode.

        Args:
        ----
            preset_mode: The preset mode to set the thermostat to.

        """
        thermostat = self.thermostat
        regulation_mode = HA_TO_VENDOR_STATE[preset_mode]
        # Always send a temperature for these presets: without one, the WG4
        # API stores an empty temperature and the thermostat falls back to an
        # unrelated value (issue #280).
        temperature = None
        if regulation_mode == REGULATION_MANUAL:
            temperature = target_temperature(thermostat)
        elif regulation_mode == REGULATION_COMFORT:
            temperature = self._comfort_temperature(thermostat)
        await self._async_set_regulation_mode(regulation_mode, temperature)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new temperature.

        Args:
        ----
            **kwargs: All arguments passed to the method.

        """
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        regulation_mode = self.thermostat.regulation_mode
        # A thermostat that only the local gateway reaches has fewer modes:
        # a WG4-series thermostat there has no comfort mode, whatever the
        # option says, also when it is in that mode already.
        supported = self.thermostat.supported_regulation_modes

        if (
            regulation_mode not in {REGULATION_MANUAL, REGULATION_COMFORT}
            or regulation_mode not in supported
        ):
            use_comfort = (
                self.options.get(CONF_USE_COMFORT_MODE)
                and REGULATION_COMFORT in supported
            )
            regulation_mode = REGULATION_COMFORT if use_comfort else REGULATION_MANUAL

        target = round(temperature * 100)
        try:
            await self._async_set_regulation_mode(regulation_mode, target)
        except HomeAssistantError as error:
            if regulation_mode != REGULATION_COMFORT or not self._gateway_sets_manual(
                error.__cause__
            ):
                raise
            # The comfort mode needs the cloud, which cannot be reached; the
            # gateway still reaches the thermostat with a manual temperature.
            # That one does not end by itself, so it is worth telling.
            _LOGGER.warning(
                "The cloud cannot be reached, so %s gets a manual temperature "
                "in place of a comfort one; it stays until the preset is changed",
                self.entity_id,
            )
            await self._async_set_regulation_mode(REGULATION_MANUAL, target)

    def _gateway_sets_manual(self, error: BaseException | None) -> bool:
        """Return whether a manual temperature can replace a failed comfort one.

        That is when the comfort mode needs the cloud and the cloud cannot be
        reached, as opposed to refusing the change, while the local gateway
        sets the manual mode itself. Where the gateway sets the comfort mode
        too, the error may be that of a thermostat that does not answer,
        which a manual temperature does not solve.
        """
        local = self.coordinator.local
        return (
            local is not None
            and REGULATION_COMFORT not in local.api.local_modes
            and isinstance(error, OJMicrolineError)
            and cloud_unreachable(error)
            and local.api.sets_on_gateway(self.idx, REGULATION_MANUAL)
        )

    def _comfort_temperature(self, thermostat: Thermostat) -> int:
        """Return the temperature to use for the comfort preset, in 1/100 °C.

        The configured comfort temperature, otherwise the comfort temperature
        stored in the thermostat, and as a last resort the current target.
        """
        if (configured := self.options.get(CONF_COMFORT_TEMPERATURE)) is not None:
            return round(float(configured) * 100)
        stored: int | None = thermostat.comfort_temperature
        return stored or target_temperature(thermostat)

    async def _async_set_regulation_mode(
        self, regulation_mode: int, temperature: int | None
    ) -> None:
        """Set the regulation mode and show it right away.

        The new mode is applied to the coordinator data immediately, so the
        state does not wait for the API, and the refresh that confirms it
        runs in the background.

        Raises
        ------
            HomeAssistantError: The API refused the update.

        """
        thermostat = self.thermostat
        try:
            await self.coordinator.async_set_regulation_mode(
                thermostat,
                regulation_mode,
                temperature=temperature,
                duration=self.options.get(CONF_COMFORT_MODE_DURATION),
            )
        except OJMicrolineError as error:
            raise HomeAssistantError(str(error)) from error

        changes: dict[str, Any] = {"regulation_mode": regulation_mode}
        if temperature is not None:
            if regulation_mode == REGULATION_MANUAL:
                changes["manual_temperature"] = temperature
            elif regulation_mode == REGULATION_COMFORT:
                changes["comfort_temperature"] = temperature
            if thermostat.set_point_temperature is not None:
                changes["set_point_temperature"] = temperature
        self.coordinator.async_set_updated_data(
            {**self.coordinator.data, self.idx: replace(thermostat, **changes)}
        )
        self.coordinator.config_entry.async_create_background_task(
            self.hass,
            self._async_delayed_request_refresh(),
            f"Refresh {thermostat.name} after an update",
        )

    async def async_set_vacation(self, start_date: date, end_date: date) -> None:
        """Schedule a vacation for this thermostat's group.

        Args:
        ----
            start_date: The first day of the vacation.
            end_date: The day normal regulation resumes.

        """
        await self.coordinator.async_change_vacation(
            self.thermostat, start_date, end_date, enabled=True
        )

    async def async_set_thermostat_mode(
        self, preset: str, temperature: float | None = None
    ) -> None:
        """Set the mode of this thermostat only, not of its whole group.

        Args:
        ----
            preset: The preset to set.
            temperature: The temperature for manual and comfort, in °C.

        """
        await self.coordinator.async_set_thermostat_mode(
            self.thermostat,
            HA_TO_VENDOR_STATE[preset],
            None if temperature is None else round(temperature * 100),
            self.options.get(CONF_COMFORT_MODE_DURATION),
        )

    async def async_flash_thermostat(self, seconds: int = 10) -> None:
        """Make this thermostat flash, to tell it apart from the others.

        Args:
        ----
            seconds: How long the thermostat flashes.

        """
        await self.coordinator.async_flash_thermostat(self.thermostat, seconds)

    async def async_cancel_vacation(self) -> None:
        """Cancel the (scheduled or active) vacation for this thermostat's group."""
        thermostat = self.thermostat
        start = wd5_date(thermostat.vacation_begin_time)
        end = wd5_date(thermostat.vacation_end_time)
        if start is None or end is None or end <= start:
            msg = "Vacation can only be cancelled on WD5-series thermostats."
            raise ServiceValidationError(msg)
        await self.coordinator.async_change_vacation(
            thermostat, start, end, enabled=False
        )

    async def async_set_schedule(
        self, days: list[str], events: list[dict[str, Any]]
    ) -> None:
        """Set the events of one or more weekdays in the group's schedule.

        Args:
        ----
            days: The weekdays to change (monday ... sunday).
            events: The day's events, each with a time and a temperature.

        """
        thermostat = self.thermostat
        # The schedule of a WG5 thermostat is in another format, which only
        # the vendor's app changes.
        if thermostat.schedule is None or is_wg5(thermostat):
            msg = "This thermostat has no schedule that can be changed."
            raise ServiceValidationError(msg)
        if not is_wd5(thermostat):
            # The thermostat itself checks the events, with its own rules.
            await self.coordinator.async_change_wg4_schedule(
                thermostat,
                [WEEKDAYS.index(day) for day in days],
                [(event[ATTR_TIME], event[ATTR_TEMPERATURE]) for event in events],
            )
            return

        def edit(schedule: dict[str, Any]) -> dict[str, Any]:
            return set_days(
                schedule,
                days,
                [(event[ATTR_TIME], event[ATTR_TEMPERATURE]) for event in events],
            )

        try:
            # Whether the events fit does not depend on the schedule they go
            # into, so this tells before anything is sent.
            edit(thermostat.schedule)
        except ScheduleError as error:
            raise ServiceValidationError(str(error)) from error
        # The coordinator applies the change to the schedule the group has
        # at that moment, which with a local gateway can be newer than this.
        await self.coordinator.async_change_schedule(thermostat, edit)

    async def _async_delayed_request_refresh(self) -> None:
        """Get delayed data from the coordinator.

        Refreshing immediately after an API call can return stale data,
        probably due to DB propagation on the API backend.

        The *ideal* fix would be to switch away from polling; the API
        does support some sort of HTTP-long-poll notification mechanism.

        As a temporary band-aid, sleep for 2 seconds and then request a
        refresh. Manual testing indicates this seems to work well enough;
        1 second was verified to be too short.
        """
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(
        self,
        hvac_mode: HVACMode,  # pylint: disable=unused-argument
    ) -> None:
        """Set new hvac mode.

        Always ignore; we only support HEATING mode.

        Args:
        ----
            hvac_mode: Currently not used.

        """
