"""Binary sensors for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import LOCAL_FAST_MAX_AGE, SOURCE_CLOUD, SOURCE_LOCAL
from .coordinator import InverterData, RockcoreConfigEntry, RockcoreCoordinator, StationData
from .entity import (
    RockcoreInverterEntity,
    RockcoreLocalInverterEntity,
    RockcoreLocalStationEntity,
    RockcoreStationEntity,
)

if TYPE_CHECKING:
    from .local import LocalHub
    from .roster import RosterStation


def _as_bool(value: Any) -> bool | None:
    """Coerce the loosely typed API flags to a bool."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return None


def alarm_attributes(alarms: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise open alarms for the attribute dictionary of an entity.

    The per-level counts are worth more than the plain total for automations.
    The cloud never clears some alarms — the "Channel N undervoltage" ones here
    have been open since commissioning — so this entity can sit at ``on``
    indefinitely. Trigger on a level count or on the count changing instead of
    on the state flipping.
    """
    levels: dict[str, int] = {}
    for alarm in alarms:
        level = alarm.get("alarmLevel")
        if level is not None:
            levels[f"level_{level}"] = levels.get(f"level_{level}", 0) + 1
    return {
        "active_alarm_count": len(alarms),
        "active_alarm_levels": levels,
        "active_alarms": [
            {
                "message": alarm.get("message"),
                "level": alarm.get("alarmLevel"),
                "device": alarm.get("deviceName"),
                "since": _alarm_timestamp(alarm),
            }
            for alarm in alarms
        ],
    }


def _alarm_timestamp(alarm: dict[str, Any]) -> str | None:
    """Alarm times are millisecond epochs delivered as strings."""
    raw = alarm.get("time") or alarm.get("createTime")
    try:
        millis = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return dt_util.utc_from_timestamp(millis / 1000).isoformat()


@dataclass(frozen=True, kw_only=True)
class RockcoreStationBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a plant-level binary sensor."""

    value_fn: Callable[[StationData], bool | None]
    attrs_fn: Callable[[StationData], dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class RockcoreInverterBinarySensorDescription(BinarySensorEntityDescription):
    """Describes an inverter-level binary sensor."""

    value_fn: Callable[[InverterData], bool | None]
    attrs_fn: Callable[[InverterData], dict[str, Any]] | None = None


STATION_BINARY_SENSORS: tuple[RockcoreStationBinarySensorDescription, ...] = (
    RockcoreStationBinarySensorDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: _as_bool(station.info.get("state")),
    ),
    RockcoreStationBinarySensorDescription(
        key="alarm",
        translation_key="alarm",
        device_class=BinarySensorDeviceClass.PROBLEM,
        # Driven by the open-alarm list, not by the plant's own ``isAlarm``
        # flag: that flag stays false even with alarms open, so it never fired.
        value_fn=lambda station: bool(station.active_alarms),
        attrs_fn=lambda station: alarm_attributes(station.active_alarms),
    ),
)


INVERTER_BINARY_SENSORS: tuple[RockcoreInverterBinarySensorDescription, ...] = (
    RockcoreInverterBinarySensorDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda inv: _as_bool(
            inv.detail.get("isOnline", inv.summary.get("isOnline"))
        ),
    ),
    RockcoreInverterBinarySensorDescription(
        key="alarm",
        translation_key="alarm",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda inv: bool(inv.active_alarms),
        attrs_fn=lambda inv: alarm_attributes(inv.active_alarms),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RockcoreConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Rockcore binary sensors."""
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    entities: list[BinarySensorEntity] = []

    if runtime.source == SOURCE_LOCAL and runtime.hub is not None:
        hub = runtime.hub
        online = STATION_BINARY_SENSORS[0]
        inverter_online = INVERTER_BINARY_SENSORS[0]
        for station in hub.roster.stations:
            entities.append(RockcoreLocalStationOnline(hub, station, online))
            entities.extend(
                RockcoreStationBinarySensor(coordinator, station.station_id, description)
                for description in STATION_BINARY_SENSORS
                if description.key == "alarm"
            )
            for inv in station.inverters:
                entities.append(RockcoreLocalInverterOnline(hub, inv.org_id, inverter_online))
                entities.extend(
                    RockcoreInverterBinarySensor(
                        coordinator, station.station_id, inv.org_id, description
                    )
                    for description in INVERTER_BINARY_SENSORS
                    if description.key == "alarm"
                )
        async_add_entities(entities)
        return

    for station_id, station in coordinator.data.items():
        entities.extend(
            RockcoreStationBinarySensor(coordinator, station_id, description)
            for description in STATION_BINARY_SENSORS
        )
        entities.extend(
            RockcoreInverterBinarySensor(coordinator, station_id, org_id, description)
            for org_id in station.inverters
            for description in INVERTER_BINARY_SENSORS
        )

    async_add_entities(entities)


class RockcoreStationBinarySensor(RockcoreStationEntity, BinarySensorEntity):
    """A plant-level binary sensor."""

    entity_description: RockcoreStationBinarySensorDescription

    def __init__(
        self,
        coordinator: RockcoreCoordinator,
        station_id: str,
        description: RockcoreStationBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, station_id)
        self.entity_description = description
        self._attr_unique_id = f"{station_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        """Return the current state."""
        return self.entity_description.value_fn(self.station)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the open alarms, when this sensor tracks them."""
        if self.entity_description.attrs_fn is None:
            return {"source": SOURCE_CLOUD}
        return self.entity_description.attrs_fn(self.station)


class RockcoreInverterBinarySensor(RockcoreInverterEntity, BinarySensorEntity):
    """An inverter-level binary sensor."""

    entity_description: RockcoreInverterBinarySensorDescription

    def __init__(
        self,
        coordinator: RockcoreCoordinator,
        station_id: str,
        org_id: str,
        description: RockcoreInverterBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, station_id, org_id)
        self.entity_description = description
        self._attr_unique_id = f"{org_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        """Return the current state."""
        return self.entity_description.value_fn(self.inverter)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the open alarms, when this sensor tracks them."""
        if self.entity_description.attrs_fn is None:
            return {"source": SOURCE_CLOUD}
        return self.entity_description.attrs_fn(self.inverter)


class RockcoreLocalStationOnline(RockcoreLocalStationEntity, BinarySensorEntity):
    """On while any inverter of the plant sent a message in the last 3 minutes."""

    def __init__(
        self, hub: LocalHub, station: RosterStation, description: BinarySensorEntityDescription
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(hub, station)
        self.entity_description = description
        self._attr_unique_id = f"{station.station_id}_{description.key}"
        self._attr_extra_state_attributes = {"source": SOURCE_LOCAL}

    def _refresh(self) -> None:
        now = dt_util.utcnow()
        self._attr_is_on = any(
            self.hub.inverters[inv.org_id].fresh(LOCAL_FAST_MAX_AGE, now)
            for inv in self.station.inverters
            if inv.org_id in self.hub.inverters
        )


class RockcoreLocalInverterOnline(RockcoreLocalInverterEntity, BinarySensorEntity):
    """On while the inverter sent a message in the last 3 minutes."""

    def __init__(
        self, hub: LocalHub, org_id: str, description: BinarySensorEntityDescription
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(hub, org_id)
        self.entity_description = description
        self._attr_unique_id = f"{org_id}_{description.key}"
        self._attr_extra_state_attributes = {"source": SOURCE_LOCAL}

    def _refresh(self) -> None:
        self._attr_is_on = self.state_data.fresh(LOCAL_FAST_MAX_AGE, dt_util.utcnow())
