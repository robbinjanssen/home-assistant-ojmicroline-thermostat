"""Miscellaneous sensors for OJ Microline thermostats."""

from __future__ import annotations

from collections.abc import Callable  # pylint: disable=import-error
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ojmicroline_thermostat import Thermostat
from ojmicroline_thermostat.const import (
    REGULATION_BOOST,
    REGULATION_COMFORT,
    SENSOR_FLOOR,
    SENSOR_ROOM,
    SENSOR_ROOM_FLOOR,
)

from .const import DOMAIN, MODE_FLOOR, MODE_ROOM, MODE_ROOM_FLOOR
from .helpers import is_wd5, is_wg5, target_temperature, wd5_local_time
from .models import OJMicrolineEntity
from .schedule import current_setpoint, schedule_attributes

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import OJMicrolineConfigEntry, OJMicrolineDataUpdateCoordinator


VENDOR_TO_HA_STATE = {
    SENSOR_FLOOR: MODE_FLOOR,
    SENSOR_ROOM: MODE_ROOM,
    SENSOR_ROOM_FLOOR: MODE_ROOM_FLOOR,
}

# A sensor's value is passed through a function of this type to format it.
ValueFormatter = Callable[[Any], Any]

# By default, a sensor's value is fetched from the Thermostat using getattr
# with the sensor description's key. This can be overridden using this type.
ValueGetterOverride = Callable[[Thermostat], Any]


@dataclass
class OJMicrolineSensorInfo:
    """Describes a sensor for the OJ Microline thermostat.

    In addition to a SensorEntityDescription for Home Assistant, it may
    include Callables to fetch the raw value (overriding the default behavior
    of using the entity description's key) and to format the raw value.
    """

    entity_description: SensorEntityDescription
    formatter: ValueFormatter | None = None
    # Defaults to getattr on the key if None
    value_getter: ValueGetterOverride | None = None
    # Create the sensor even without a value, e.g. when the first energy
    # request failed.
    always_create: bool = False
    # Create the sensor for these thermostats even without a value: a
    # thermostat on the local gateway has not measured anything right after
    # it connected, or after a restart.
    create_for: Callable[[Thermostat], bool] | None = None


def _get_value(
    thermostat: Thermostat,
    desc: SensorEntityDescription,
    value_getter: ValueGetterOverride | None,
) -> Any:
    """Fetch a value from the thermostat by using the getter override.

    If it exists, use it, otherwise it fetches the value using getattr
    with the description's key.
    """
    if value_getter:
        return value_getter(thermostat)
    return getattr(thermostat, desc.key)


def _mode_time(thermostat: Thermostat, value: Any, *, active: bool) -> Any:
    """Return a mode's begin/end time while that mode is active."""
    if not active:
        return None
    return wd5_local_time(value) if is_wd5(thermostat) else value


def _temp_formatter(temp: Any) -> float | None:
    """Format the temperature; None while it is not known."""
    return None if temp is None else float(temp) / 100


SENSOR_TYPES: list[OJMicrolineSensorInfo] = [
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="temperature_room",
            icon="mdi:home-thermometer",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            key="temperature_room",
        ),
        formatter=_temp_formatter,
        create_for=is_wd5,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="temperature_floor",
            icon="mdi:heating-coil",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            key="temperature_floor",
        ),
        formatter=_temp_formatter,
        create_for=is_wd5,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="min_temperature",
            icon="mdi:thermometer-chevron-down",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            key="min_temperature",
        ),
        formatter=_temp_formatter,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="max_temperature",
            icon="mdi:thermometer-chevron-up",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            key="max_temperature",
        ),
        formatter=_temp_formatter,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="temperature_set_point",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            key="temperature_set_point",
        ),
        formatter=_temp_formatter,
        value_getter=target_temperature,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="energy_usage",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
            key="energy_usage",
        ),
        # Unknown until fetched: 0 kWh would look like a meter reset.
        value_getter=lambda thermostat: (
            None if thermostat.energy is None else thermostat.get_current_energy()
        ),
        always_create=True,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="power",
            native_unit_of_measurement=UnitOfPower.WATT,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            key="power",
        ),
        value_getter=lambda thermostat: thermostat.get_current_power(),
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="sensor_mode",
            icon="mdi:thermometer-lines",
            key="sensor_mode",
        ),
        formatter=VENDOR_TO_HA_STATE.get,
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="boost_end_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            key="boost_end_time",
        ),
        value_getter=lambda thermostat: _mode_time(
            thermostat,
            thermostat.boost_end_time,
            active=thermostat.regulation_mode == REGULATION_BOOST,
        ),
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="comfort_end_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            key="comfort_end_time",
        ),
        value_getter=lambda thermostat: _mode_time(
            thermostat,
            thermostat.comfort_end_time,
            active=thermostat.regulation_mode == REGULATION_COMFORT,
        ),
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="vacation_begin_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            key="vacation_begin_time",
        ),
        value_getter=lambda thermostat: _mode_time(
            thermostat,
            thermostat.vacation_begin_time,
            active=bool(thermostat.vacation_mode),
        ),
    ),
    OJMicrolineSensorInfo(
        SensorEntityDescription(
            translation_key="vacation_end_time",
            device_class=SensorDeviceClass.TIMESTAMP,
            key="vacation_end_time",
        ),
        value_getter=lambda thermostat: _mode_time(
            thermostat,
            thermostat.vacation_end_time,
            active=bool(thermostat.vacation_mode),
        ),
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OJMicrolineConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Load all OJMicroline Thermostat sensors.

    Args:
    ----
        hass: The HomeAssistant instance.
        entry: The ConfigEntry containing the user input.
        async_add_entities: The callback to provide the created entities to.

    """
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = []

    for idx in coordinator.data.keys():  # noqa: SIM118
        for info in SENSOR_TYPES:
            # Different models of thermostat support different sensors;
            # skip creating entities if the value is None. The raw attribute
            # is checked too, so that sensors that only have a value in a
            # certain mode (e.g. comfort end time) exist regardless of the
            # mode the thermostat happens to be in at startup.
            thermostat = coordinator.data[idx]
            raw = getattr(thermostat, info.entity_description.key, None)
            val = _get_value(thermostat, info.entity_description, info.value_getter)
            wanted = info.create_for is not None and info.create_for(thermostat)
            if info.always_create or wanted or raw is not None or val is not None:
                entities.append(
                    OJMicrolineSensor(
                        coordinator,
                        idx,
                        info.entity_description,
                        info.formatter,
                        info.value_getter,
                    )
                )

        # The WD5 and WG4 series report a schedule in the format the sensor
        # reads. A WG4 thermostat on the local connection reports its own,
        # which may come after the setup. The library passes the schedule of
        # a WG5 thermostat on in the cloud's own format, which the sensor
        # cannot read (issue 496).
        thermostat = coordinator.data[idx]
        local_wg4 = coordinator.wg4_api is not None and coordinator.local is not None
        if is_wg5(thermostat):
            # Version 2.6.0 registered a schedule sensor for it that never
            # worked; remove what it left in the entity registry.
            registry = er.async_get(hass)
            stale = registry.async_get_entity_id("sensor", DOMAIN, f"{idx}_schedule")
            if stale is not None:
                registry.async_remove(stale)
        elif thermostat.schedule is not None or local_wg4:
            entities.append(OJMicrolineScheduleSensor(coordinator, idx))

    async_add_entities(entities)


class OJMicrolineSensor(OJMicrolineEntity, SensorEntity):
    """Defines an OJ Microline Sensor."""

    entity_description: SensorEntityDescription
    formatter: ValueFormatter | None
    value_getter: ValueGetterOverride | None

    def __init__(  # pylint: disable=too-many-arguments
        self,
        coordinator: OJMicrolineDataUpdateCoordinator,
        idx: str,
        entity_description: SensorEntityDescription,
        formatter: ValueFormatter | None,
        value_getter: ValueGetterOverride | None,
    ) -> None:
        """Initialise the entity.

        Args:
        ----
            coordinator: The data coordinator updating the models.
            idx: The identifier for this entity.
            key: The key to get the sensor info from BINARY_SENSOR_TYPES.

        """
        super().__init__(coordinator, idx)

        self.entity_description = entity_description
        self.formatter = formatter
        self.value_getter = value_getter

        self._attr_unique_id = f"{idx}_{self.entity_description.key}"

    @property
    def available(self) -> bool:
        """Get the availability status.

        Returns
        -------
            True if the data is up to date and the thermostat is online.

        """
        return super().available and self.thermostat.online

    @property
    def native_value(self) -> Any | None:
        """Return the state of the sensor.

        Returns
        -------
            The current state value of the sensor.

        """
        thermostat = self.thermostat
        val = _get_value(thermostat, self.entity_description, self.value_getter)
        if self.formatter is not None:
            return self.formatter(val)
        return val


class OJMicrolineScheduleSensor(OJMicrolineEntity, SensorEntity):
    """The weekly schedule of a WD5 thermostat's group, or of a WG4 thermostat.

    The state is the temperature the schedule prescribes right now; the
    attributes list each weekday's events, the series, whose rules the
    schedule card follows, and the limits of the thermostat in °C.

    The schedule of a WD5 group is a setting of the group, which stays
    available while a thermostat is offline. That of a WG4 thermostat is its
    own, and is what it reported last.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "schedule"
    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: OJMicrolineDataUpdateCoordinator, idx: str) -> None:
        """Initialise the entity."""
        super().__init__(coordinator, idx)
        self._attr_unique_id = f"{idx}_schedule"

    @property
    def native_value(self) -> float | None:
        """Return the temperature the schedule prescribes now."""
        schedule = self.thermostat.schedule
        return None if schedule is None else current_setpoint(schedule, dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the active events per weekday, the series and the limits."""
        thermostat = self.thermostat
        if thermostat.schedule is None:
            return None
        return {
            **schedule_attributes(thermostat.schedule),
            "series": "wd5" if is_wd5(thermostat) else "wg4",
            "min_temperature": thermostat.min_temperature / 100,
            "max_temperature": thermostat.max_temperature / 100,
        }

    @property
    def available(self) -> bool:
        """Return whether the schedule is known, see the class."""
        return super().available and (is_wd5(self.thermostat) or self.thermostat.online)
