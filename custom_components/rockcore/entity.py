"""Base entities for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import InverterData, RockcoreCoordinator, StationData

if TYPE_CHECKING:
    from .local import InverterState, LocalHub
    from .roster import RosterStation

CONFIGURATION_URL = "https://app.rc-ess.com/login/app/26"


class RockcoreStationEntity(CoordinatorEntity[RockcoreCoordinator]):
    """An entity that belongs to a plant."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: RockcoreCoordinator, station_id: str) -> None:
        """Initialise the entity."""
        super().__init__(coordinator)
        self._station_id = station_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"station_{station_id}")},
            manufacturer=MANUFACTURER,
            name=self.station.name,
            model="Plant",
            configuration_url=CONFIGURATION_URL,
        )

    @property
    def station(self) -> StationData:
        """The plant this entity belongs to."""
        return self.coordinator.data[self._station_id]

    @property
    def available(self) -> bool:
        """Whether the last poll returned this plant."""
        return super().available and self._station_id in (self.coordinator.data or {})


class RockcoreInverterEntity(CoordinatorEntity[RockcoreCoordinator]):
    """An entity that belongs to a microinverter."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: RockcoreCoordinator, station_id: str, org_id: str) -> None:
        """Initialise the entity."""
        super().__init__(coordinator)
        self._station_id = station_id
        self._org_id = org_id
        inverter = self.inverter
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"device_{org_id}")},
            manufacturer=MANUFACTURER,
            name=inverter.name,
            model=inverter.model,
            sw_version=inverter.firmware,
            serial_number=inverter.serial,
            via_device=(DOMAIN, f"station_{station_id}"),
            configuration_url=CONFIGURATION_URL,
        )

    @property
    def inverter(self) -> InverterData:
        """The microinverter this entity belongs to."""
        return self.coordinator.data[self._station_id].inverters[self._org_id]

    @property
    def available(self) -> bool:
        """Whether the last poll returned this inverter."""
        if not super().available:
            return False
        station = (self.coordinator.data or {}).get(self._station_id)
        return station is not None and self._org_id in station.inverters


class RockcoreLocalEntity(Entity):
    """An entity fed by the local MQTT hub.

    Values are recomputed on every message of its inverter (any inverter for
    the plant) and on the hub's 30 s tick, so a stale value turns unavailable
    without waiting for a new message.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    #: Only messages of this inverter refresh the entity (None: every message).
    _listen_org_id: str | None = None

    def __init__(self, hub: LocalHub) -> None:
        """Initialise the entity."""
        self.hub = hub

    def _refresh(self) -> None:
        """Recompute the state attributes from the hub."""
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        """Start listening to the hub."""
        await super().async_added_to_hass()
        self._refresh()
        self.async_on_remove(self.hub.async_add_listener(self._handle_hub_update))

    @callback
    def _handle_hub_update(self, org_id: str | None) -> None:
        if org_id is not None and self._listen_org_id not in (None, org_id):
            return
        self._refresh()
        self.async_write_ha_state()


class RockcoreLocalStationEntity(RockcoreLocalEntity):
    """A local entity that belongs to a plant."""

    def __init__(self, hub: LocalHub, station: RosterStation) -> None:
        """Initialise the entity."""
        super().__init__(hub)
        self.station = station
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"station_{station.station_id}")},
            manufacturer=MANUFACTURER,
            name=station.name,
            model="Plant",
            configuration_url=CONFIGURATION_URL,
        )


class RockcoreLocalInverterEntity(RockcoreLocalEntity):
    """A local entity that belongs to a microinverter."""

    def __init__(self, hub: LocalHub, org_id: str) -> None:
        """Initialise the entity."""
        super().__init__(hub)
        self._listen_org_id = org_id
        self.state_data: InverterState = hub.inverters[org_id]
        info = self.state_data.info
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"device_{org_id}")},
            manufacturer=MANUFACTURER,
            name=info.name or info.serial,
            model=info.model,
            sw_version=self.state_data.firmware,
            serial_number=info.serial,
            via_device=(DOMAIN, f"station_{info.station_id}"),
            configuration_url=CONFIGURATION_URL,
        )
