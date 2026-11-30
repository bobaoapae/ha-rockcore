"""Sensors for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfMass,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import LOCAL_FAST_MAX_AGE, LOCAL_SLOW_MAX_AGE, SOURCE_CLOUD, SOURCE_LOCAL
from .coordinator import InverterData, RockcoreConfigEntry, RockcoreCoordinator, StationData
from .entity import (
    RockcoreInverterEntity,
    RockcoreLocalInverterEntity,
    RockcoreLocalStationEntity,
    RockcoreStationEntity,
)
from .local_protocol import (
    INPUT_COUNT,
    as_number,
    grid_frequency,
    input_current,
    input_key,
    input_voltage,
)

if TYPE_CHECKING:
    from .local import InverterState, LocalHub
    from .roster import RosterStation

#: Sensors that come from the cloud alarm list in both modes.
ALARM_SENSOR_KEYS: Final = frozenset({"active_alarms", "isolated_alarm_inverters", "latest_alarm"})


def _as_float(value: Any) -> float | None:
    """Coerce the loosely typed API values (str, int, float, None) to a float."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _wh_to_kwh(value: Any) -> float | None:
    """The API reports energy counters in whole watt-hours."""
    watt_hours = _as_float(value)
    return None if watt_hours is None else watt_hours / 1000


def _lifetime_kwh(value: Any) -> float | None:
    """Lifetime yield, guarding against a spurious zero from the cloud.

    These sensors are ``total_increasing``, so a drop to zero would be read as a
    meter reset and the whole counter would be added to the statistics a second
    time. A commissioned plant never goes back to zero lifetime production, so
    treat a reported 0 as "unknown" and let the next poll fill the gap.
    """
    kwh = _wh_to_kwh(value)
    return None if not kwh else kwh


def _tonnes_to_kg(value: Any) -> float | None:
    """The eco counters are reported in tonnes."""
    tonnes = _as_float(value)
    return None if tonnes is None else tonnes * 1000


def _as_timestamp(value: Any) -> datetime | None:
    """``lastUpdateTime`` is a millisecond epoch, delivered as a string."""
    millis = _as_float(value)
    if not millis:
        return None
    return dt_util.utc_from_timestamp(millis / 1000)


def _latest_alarm_attrs(station: StationData) -> dict[str, Any]:
    """Detail of the most recent alarm, for the attribute dictionary."""
    alarm = station.latest_alarm or {}
    return {
        "level": alarm.get("alarmLevel"),
        "device": alarm.get("deviceName"),
        "recovered": alarm.get("recovered"),
        "confirmed": alarm.get("confirmed"),
        "time": _as_timestamp(alarm.get("time")),
        "recovered_at": _as_timestamp(alarm.get("recoverTime")),
    }


def _isolated_alarm_attrs(station: StationData) -> dict[str, Any]:
    """Per-inverter breakdown of the isolated-alarm analysis.

    Reported but never alerted on: the thresholds were calibrated on a week of
    data with no actual failure in it, so the numbers are here to be watched
    before anything is wired to them.
    """
    stats = station.alarm_stats
    return {
        "alarms_examined": stats.total,
        "isolated_alarms": stats.isolated_total,
        "fleet_median": stats.median_isolated,
        "flagged_inverters": stats.flagged,
        "per_inverter": {
            name: {
                "isolated": entry.isolated,
                "days": entry.isolated_days,
                "days_recent": entry.isolated_days_recent,
                "flagged": entry.flagged,
            }
            for name, entry in sorted(stats.per_device.items())
        },
    }


@dataclass(frozen=True, kw_only=True)
class RockcoreStationSensorDescription(SensorEntityDescription):
    """Describes a plant-level sensor."""

    value_fn: Callable[[StationData], Any]
    attrs_fn: Callable[[StationData], dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class RockcoreInverterSensorDescription(SensorEntityDescription):
    """Describes an inverter-level sensor."""

    value_fn: Callable[[InverterData], Any]


STATION_SENSORS: tuple[RockcoreStationSensorDescription, ...] = (
    RockcoreStationSensorDescription(
        key="power",
        translation_key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda station: _as_float(station.info.get("power")),
    ),
    RockcoreStationSensorDescription(
        key="energy_today",
        translation_key="energy_today",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda station: _wh_to_kwh(station.info.get("dayEnergy")),
    ),
    RockcoreStationSensorDescription(
        key="energy_month",
        translation_key="energy_month",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda station: _wh_to_kwh(station.info.get("monthEnergy")),
    ),
    RockcoreStationSensorDescription(
        key="energy_year",
        translation_key="energy_year",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda station: _wh_to_kwh(station.info.get("yearEnergy")),
    ),
    RockcoreStationSensorDescription(
        key="energy_total",
        translation_key="energy_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda station: _lifetime_kwh(station.info.get("accEnergy")),
    ),
    RockcoreStationSensorDescription(
        key="capacity",
        translation_key="capacity",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: _as_float(station.info.get("installCapacity")),
    ),
    RockcoreStationSensorDescription(
        key="efficiency",
        translation_key="efficiency",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: _as_float(station.info.get("efficiency")),
    ),
    RockcoreStationSensorDescription(
        key="co2_avoided",
        translation_key="co2_avoided",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: _tonnes_to_kg(station.info.get("saveCarbonNum")),
    ),
    RockcoreStationSensorDescription(
        key="last_update",
        translation_key="last_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: _as_timestamp(station.info.get("lastUpdateTime")),
    ),
    RockcoreStationSensorDescription(
        key="active_alarms",
        translation_key="active_alarms",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: len(station.active_alarms),
    ),
    RockcoreStationSensorDescription(
        key="isolated_alarm_inverters",
        translation_key="isolated_alarm_inverters",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: len(station.alarm_stats.flagged),
        attrs_fn=_isolated_alarm_attrs,
    ),
    RockcoreStationSensorDescription(
        key="latest_alarm",
        translation_key="latest_alarm",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: (station.latest_alarm or {}).get("message"),
        attrs_fn=_latest_alarm_attrs,
    ),
)


INVERTER_SENSORS: tuple[RockcoreInverterSensorDescription, ...] = (
    RockcoreInverterSensorDescription(
        key="power",
        translation_key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda inv: _as_float(inv.data.get("power", inv.summary.get("power"))),
    ),
    RockcoreInverterSensorDescription(
        key="energy_today",
        translation_key="energy_today",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda inv: _wh_to_kwh(inv.data.get("dayEnergy", inv.summary.get("energy"))),
    ),
    RockcoreInverterSensorDescription(
        key="energy_month",
        translation_key="energy_month",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda inv: _wh_to_kwh(inv.data.get("monthEnergy")),
    ),
    RockcoreInverterSensorDescription(
        key="energy_year",
        translation_key="energy_year",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda inv: _wh_to_kwh(inv.data.get("yearEnergy")),
    ),
    RockcoreInverterSensorDescription(
        key="energy_total",
        translation_key="energy_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda inv: _lifetime_kwh(inv.data.get("accEnergy")),
    ),
    RockcoreInverterSensorDescription(
        key="grid_voltage",
        translation_key="grid_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda inv: _as_float(inv.detail.get("volt")),
    ),
    RockcoreInverterSensorDescription(
        key="grid_frequency",
        translation_key="grid_frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda inv: _as_float(inv.detail.get("frequency")),
    ),
    RockcoreInverterSensorDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda inv: _as_float(inv.detail.get("temperature")),
    ),
    RockcoreInverterSensorDescription(
        key="wifi_strength",
        translation_key="wifi_strength",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda inv: _as_float(inv.detail.get("wifiStrength")),
    ),
    RockcoreInverterSensorDescription(
        key="last_update",
        translation_key="last_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda inv: _as_timestamp(
            inv.detail.get("lastUpdateTime", inv.summary.get("lastUpdateTime"))
        ),
    ),
)


def _pv_descriptions(index: int) -> tuple[RockcoreInverterSensorDescription, ...]:
    """Build the three sensors of one MPPT input (1-based ``index``)."""
    slot = index - 1

    def _field(name: str) -> Callable[[InverterData], Any]:
        def _value(inv: InverterData) -> Any:
            inputs = inv.pv_inputs
            if slot >= len(inputs):
                return None
            return _as_float(inputs[slot].get(name))

        return _value

    return (
        RockcoreInverterSensorDescription(
            key=f"pv{index}_power",
            translation_key="pv_power",
            translation_placeholders={"index": str(index)},
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=0,
            value_fn=_field("power"),
        ),
        RockcoreInverterSensorDescription(
            key=f"pv{index}_voltage",
            translation_key="pv_voltage",
            translation_placeholders={"index": str(index)},
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=1,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_field("volt"),
        ),
        RockcoreInverterSensorDescription(
            key=f"pv{index}_current",
            translation_key="pv_current",
            translation_placeholders={"index": str(index)},
            device_class=SensorDeviceClass.CURRENT,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=2,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_field("current"),
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RockcoreConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Rockcore sensors."""
    runtime = entry.runtime_data
    if runtime.source == SOURCE_LOCAL and runtime.hub is not None:
        async_add_entities(_local_entities(runtime.coordinator, runtime.hub))
        return

    coordinator = runtime.coordinator
    entities: list[SensorEntity] = []

    for station_id, station in coordinator.data.items():
        entities.extend(
            RockcoreStationSensor(coordinator, station_id, description)
            for description in STATION_SENSORS
        )
        for org_id, inverter in station.inverters.items():
            entities.extend(
                RockcoreInverterSensor(coordinator, station_id, org_id, description)
                for description in INVERTER_SENSORS
            )
            for index in range(1, len(inverter.pv_inputs) + 1):
                entities.extend(
                    RockcoreInverterSensor(coordinator, station_id, org_id, description)
                    for description in _pv_descriptions(index)
                )

    async_add_entities(entities)


class RockcoreStationSensor(RockcoreStationEntity, SensorEntity):
    """A plant-level sensor."""

    entity_description: RockcoreStationSensorDescription

    def __init__(
        self,
        coordinator: RockcoreCoordinator,
        station_id: str,
        description: RockcoreStationSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, station_id)
        self.entity_description = description
        self._attr_unique_id = f"{station_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        """Return the current value."""
        return self.entity_description.value_fn(self.station)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the extra detail this sensor carries, if any."""
        attrs: dict[str, Any] = {}
        if self.entity_description.attrs_fn is not None:
            attrs.update(self.entity_description.attrs_fn(self.station))
        if self.entity_description.key not in ALARM_SENSOR_KEYS:
            attrs["source"] = SOURCE_CLOUD
        return attrs or None


class RockcoreInverterSensor(RockcoreInverterEntity, SensorEntity):
    """An inverter-level sensor."""

    entity_description: RockcoreInverterSensorDescription

    def __init__(
        self,
        coordinator: RockcoreCoordinator,
        station_id: str,
        org_id: str,
        description: RockcoreInverterSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, station_id, org_id)
        self.entity_description = description
        self._attr_unique_id = f"{org_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        """Return the current value."""
        return self.entity_description.value_fn(self.inverter)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Tell where the reading came from."""
        return {"source": SOURCE_CLOUD}


# ---------------------------------------------------------------------------
# Local source
# ---------------------------------------------------------------------------

type LocalInverterFn = Callable[["LocalHub", "InverterState", datetime], Any]
type LocalStationFn = Callable[["LocalHub", "RosterStation", datetime], Any]


def _kwh(watt_hours: float | None) -> float | None:
    return None if watt_hours is None else watt_hours / 1000


def _local_number(
    key: str, max_age: Any, convert: Callable[[Any], Any] = as_number
) -> LocalInverterFn:
    def _value(hub: LocalHub, state: InverterState, now: datetime) -> Any:
        return convert(state.value(key, max_age, now))

    return _value


def _inverter_energy(period: str | None) -> LocalInverterFn:
    def _value(hub: LocalHub, state: InverterState, now: datetime) -> Any:
        kwh = _kwh(hub.energy.inverter_energy(state.info.org_id, period, dt_util.as_local(now)))
        if period is None and not kwh:
            return None  # same guard as the cloud lifetime counter
        return kwh

    return _value


def _station_energy(period: str | None) -> LocalStationFn:
    def _value(hub: LocalHub, station: RosterStation, now: datetime) -> Any:
        kwh = _kwh(hub.energy.plant_energy(station.station_id, period, dt_util.as_local(now)))
        if period is None and not kwh:
            return None
        return kwh

    return _value


def _inverter_dc_power(hub: LocalHub, state: InverterState, now: datetime) -> float | None:
    values = [
        as_number(state.value(input_key(index, 1), LOCAL_FAST_MAX_AGE, now))
        for index in range(1, min(state.info.pv_inputs, INPUT_COUNT) + 1)
    ]
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _pv_voltage(index: int) -> LocalInverterFn:
    return _local_number(input_key(index, 2), LOCAL_FAST_MAX_AGE, input_voltage)


def _pv_current(index: int) -> LocalInverterFn:
    def _value(hub: LocalHub, state: InverterState, now: datetime) -> Any:
        power = state.value(input_key(index, 1), LOCAL_FAST_MAX_AGE, now)
        voltage = input_voltage(state.value(input_key(index, 2), LOCAL_FAST_MAX_AGE, now))
        return input_current(power, voltage)

    return _value


def _pv_energy(index: int) -> LocalInverterFn:
    def _value(hub: LocalHub, state: InverterState, now: datetime) -> Any:
        kwh = _kwh(hub.energy.input_energy(state.info.org_id, index))
        return kwh or None

    return _value


def _sum_inverters(fn: LocalInverterFn) -> LocalStationFn:
    def _value(hub: LocalHub, station: RosterStation, now: datetime) -> Any:
        values = [
            fn(hub, hub.inverters[inv.org_id], now)
            for inv in station.inverters
            if inv.org_id in hub.inverters
        ]
        present = [value for value in values if value is not None]
        return sum(present) if present else None

    return _value


_station_power = _sum_inverters(_local_number("p5", LOCAL_SLOW_MAX_AGE))


def _station_last_seen(hub: LocalHub, station: RosterStation) -> float | None:
    values = [
        seen for inv in station.inverters if (seen := hub.last_seen(inv.org_id)) is not None
    ]
    return max(values) if values else None


def _station_efficiency(hub: LocalHub, station: RosterStation, now: datetime) -> float | None:
    power = _station_power(hub, station, now)
    if power is None and hub.power_is_off(_station_last_seen(hub, station)):
        power = 0.0
    if power is None or not station.install_capacity:
        return None
    return power / (station.install_capacity * 1000) * 100


def _station_co2(hub: LocalHub, station: RosterStation, now: datetime) -> float | None:
    ratio = station.co2_kg_per_wh
    total = hub.energy.plant_energy(station.station_id, None, now)
    if ratio is None or not total:
        return None
    return total * ratio


def _station_last_message(hub: LocalHub, station: RosterStation, now: datetime) -> datetime | None:
    times = [
        hub.inverters[inv.org_id].last_message
        for inv in station.inverters
        if inv.org_id in hub.inverters
    ]
    present = [when for when in times if when is not None]
    return max(present) if present else None


@dataclass(frozen=True, kw_only=True)
class LocalSpec[FnT]:
    """How a sensor is computed in local mode."""

    value_fn: FnT
    #: A power reading: 0 instead of unavailable when stale after sunset.
    zero_at_night: bool = False


LOCAL_INVERTER_SPECS: dict[str, LocalSpec[LocalInverterFn]] = {
    "power": LocalSpec(value_fn=_local_number("p5", LOCAL_SLOW_MAX_AGE), zero_at_night=True),
    "energy_today": LocalSpec(value_fn=_inverter_energy("day")),
    "energy_month": LocalSpec(value_fn=_inverter_energy("month")),
    "energy_year": LocalSpec(value_fn=_inverter_energy("year")),
    "energy_total": LocalSpec(value_fn=_inverter_energy(None)),
    "grid_voltage": LocalSpec(value_fn=_local_number("p1", LOCAL_FAST_MAX_AGE)),
    "grid_frequency": LocalSpec(value_fn=_local_number("p2", LOCAL_FAST_MAX_AGE, grid_frequency)),
    "temperature": LocalSpec(value_fn=_local_number("p4", LOCAL_FAST_MAX_AGE)),
    "wifi_strength": LocalSpec(value_fn=_local_number("p7", LOCAL_FAST_MAX_AGE)),
    "last_update": LocalSpec(value_fn=lambda hub, state, now: state.last_message),
}

LOCAL_STATION_SPECS: dict[str, LocalSpec[LocalStationFn]] = {
    "power": LocalSpec(value_fn=_station_power, zero_at_night=True),
    "energy_today": LocalSpec(value_fn=_station_energy("day")),
    "energy_month": LocalSpec(value_fn=_station_energy("month")),
    "energy_year": LocalSpec(value_fn=_station_energy("year")),
    "energy_total": LocalSpec(value_fn=_station_energy(None)),
    "capacity": LocalSpec(value_fn=lambda hub, station, now: station.install_capacity),
    "efficiency": LocalSpec(value_fn=_station_efficiency),
    "co2_avoided": LocalSpec(value_fn=_station_co2),
    "last_update": LocalSpec(value_fn=_station_last_message),
}

DC_POWER_DESCRIPTION = SensorEntityDescription(
    key="dc_power",
    translation_key="dc_power",
    device_class=SensorDeviceClass.POWER,
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
)

LAST_LOCAL_MESSAGE_DESCRIPTION = SensorEntityDescription(
    key="last_local_message",
    translation_key="last_local_message",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)


def _pv_energy_description(index: int) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=f"pv{index}_energy",
        translation_key="pv_energy",
        translation_placeholders={"index": str(index)},
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    )


def _local_pv_specs(index: int) -> list[tuple[SensorEntityDescription, LocalSpec[LocalInverterFn]]]:
    power, voltage, current = _pv_descriptions(index)
    return [
        (
            power,
            LocalSpec(
                value_fn=_local_number(input_key(index, 1), LOCAL_FAST_MAX_AGE),
                zero_at_night=True,
            ),
        ),
        (voltage, LocalSpec(value_fn=_pv_voltage(index))),
        (current, LocalSpec(value_fn=_pv_current(index))),
        (_pv_energy_description(index), LocalSpec(value_fn=_pv_energy(index))),
    ]


def _local_entities(alarms: RockcoreCoordinator, hub: LocalHub) -> list[SensorEntity]:
    """Entities of the local mode: local readings plus the cloud alarm sensors."""
    entities: list[SensorEntity] = []
    for station in hub.roster.stations:
        for description in STATION_SENSORS:
            if description.key in ALARM_SENSOR_KEYS:
                entities.append(RockcoreStationSensor(alarms, station.station_id, description))
            elif spec := LOCAL_STATION_SPECS.get(description.key):
                entities.append(RockcoreLocalStationSensor(hub, station, description, spec))
        entities.append(
            RockcoreLocalStationSensor(
                hub,
                station,
                DC_POWER_DESCRIPTION,
                LocalSpec(value_fn=_sum_inverters(_inverter_dc_power), zero_at_night=True),
            )
        )
        for inv in station.inverters:
            org_id = inv.org_id
            pairs: list[tuple[SensorEntityDescription, LocalSpec[LocalInverterFn]]] = [
                (description, LOCAL_INVERTER_SPECS[description.key])
                for description in INVERTER_SENSORS
                if description.key in LOCAL_INVERTER_SPECS
            ]
            pairs.append(
                (DC_POWER_DESCRIPTION, LocalSpec(value_fn=_inverter_dc_power, zero_at_night=True))
            )
            pairs.append(
                (
                    LAST_LOCAL_MESSAGE_DESCRIPTION,
                    LocalSpec(value_fn=lambda hub, state, now: state.last_message),
                )
            )
            for index in range(1, min(inv.pv_inputs, INPUT_COUNT) + 1):
                pairs.extend(_local_pv_specs(index))
            entities.extend(
                RockcoreLocalInverterSensor(hub, org_id, description, spec)
                for description, spec in pairs
            )
    return entities


def _apply_spec(
    entity: SensorEntity,
    hub: LocalHub,
    spec: LocalSpec[Any],
    value: Any,
    last_seen: float | None,
) -> None:
    if value is None and spec.zero_at_night and hub.power_is_off(last_seen):
        value = 0.0
    entity._attr_native_value = value  # noqa: SLF001
    entity._attr_available = value is not None  # noqa: SLF001


class RockcoreLocalStationSensor(RockcoreLocalStationEntity, SensorEntity):
    """A plant-level sensor computed from the local readings."""

    # Changes with every message; not worth a recorder row each time.
    _unrecorded_attributes = frozenset({"proxy_status"})

    def __init__(
        self,
        hub: LocalHub,
        station: RosterStation,
        description: SensorEntityDescription,
        spec: LocalSpec[LocalStationFn],
    ) -> None:
        """Initialise the sensor."""
        super().__init__(hub, station)
        self.entity_description = description
        self._spec = spec
        self._attr_unique_id = f"{station.station_id}_{description.key}"

    def _refresh(self) -> None:
        value = self._spec.value_fn(self.hub, self.station, dt_util.utcnow())
        _apply_spec(self, self.hub, self._spec, value, _station_last_seen(self.hub, self.station))
        attrs: dict[str, Any] = {"source": SOURCE_LOCAL}
        if self.entity_description.key == "last_update" and self.hub.proxy_status is not None:
            attrs["proxy_status"] = self.hub.proxy_status
        self._attr_extra_state_attributes = attrs


class RockcoreLocalInverterSensor(RockcoreLocalInverterEntity, SensorEntity):
    """An inverter-level sensor computed from the local readings."""

    # Change with every message; not worth a recorder row each time.
    _unrecorded_attributes = frozenset({"messages", "last_kind"})

    def __init__(
        self,
        hub: LocalHub,
        org_id: str,
        description: SensorEntityDescription,
        spec: LocalSpec[LocalInverterFn],
    ) -> None:
        """Initialise the sensor."""
        super().__init__(hub, org_id)
        self.entity_description = description
        self._spec = spec
        self._attr_unique_id = f"{org_id}_{description.key}"

    def _refresh(self) -> None:
        value = self._spec.value_fn(self.hub, self.state_data, dt_util.utcnow())
        _apply_spec(
            self, self.hub, self._spec, value, self.hub.last_seen(self.state_data.info.org_id)
        )
        attrs: dict[str, Any] = {"source": SOURCE_LOCAL}
        if self.entity_description.key == "last_local_message":
            attrs.update(
                {
                    "messages": self.state_data.messages,
                    "last_kind": self.state_data.last_kind,
                    "firmware": self.state_data.firmware,
                }
            )
        self._attr_extra_state_attributes = attrs
