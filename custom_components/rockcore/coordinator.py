"""Data coordinator for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .alarm_stats import AlarmStats, DeviceAlarmStats, compute_alarm_stats
from .api import RockcoreAuthError, RockcoreClient, RockcoreError
from .const import (
    ALARM_COINCIDENCE_WINDOW,
    ALARM_HISTORY_DAYS,
    ALARM_RECENT_DAYS,
    ALARM_RECENT_DAYS_MIN,
    ALARM_SCAN_INTERVAL,
    DOMAIN,
    SOURCE_CLOUD,
)

if TYPE_CHECKING:
    from .local import LocalHub
    from .roster import Roster

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class RockcoreData:
    """Runtime data of a config entry."""

    #: ``cloud``: polls everything. ``local``: an :class:`AlarmCoordinator`.
    coordinator: RockcoreCoordinator
    source: str = SOURCE_CLOUD
    #: The MQTT listener, in local mode only.
    hub: LocalHub | None = None


type RockcoreConfigEntry = ConfigEntry[RockcoreData]


@dataclass(slots=True)
class InverterData:
    """Everything known about a single microinverter."""

    org_id: str
    #: Row from ``/station/item/page`` (name, sn, power, energy, isOnline...).
    summary: dict[str, Any] = field(default_factory=dict)
    #: ``/device/data/{id}`` — the energy counters (day/month/year/total).
    data: dict[str, Any] = field(default_factory=dict)
    #: ``/device/detail/{id}`` — grid voltage, frequency, temperature, pvList.
    detail: dict[str, Any] = field(default_factory=dict)
    #: Alarms of this inverter that have not recovered yet.
    active_alarms: list[dict[str, Any]] = field(default_factory=list)
    #: Isolated-alarm score of this inverter, see :mod:`.alarm_stats`.
    alarm_stats: DeviceAlarmStats = field(default_factory=DeviceAlarmStats)

    @property
    def serial(self) -> str:
        """Serial number as printed on the unit."""
        return str(self.summary.get("sn") or self.detail.get("sn") or self.org_id)

    @property
    def mdm_id(self) -> str | None:
        """UUID-style device id (``dev_...``), the one alarms are tagged with."""
        mdm = self.summary.get("devMdmId") or self.detail.get("devMdmId")
        return str(mdm) if mdm else None

    @property
    def name(self) -> str:
        """Display name, which defaults to the serial number in the app."""
        return str(self.summary.get("name") or self.detail.get("name") or self.serial)

    @property
    def model(self) -> str | None:
        """Hardware model, e.g. ``RC8021``."""
        model = self.data.get("model") or self.detail.get("model")
        return str(model) if model else None

    @property
    def firmware(self) -> str | None:
        """Firmware (OTA) version reported by the inverter."""
        version = self.data.get("otaVersion") or self.detail.get("otaVersion")
        return str(version) if version else None

    @property
    def pv_inputs(self) -> list[dict[str, Any]]:
        """The per-panel MPPT inputs of this inverter."""
        pv_list = self.detail.get("pvList")
        return pv_list if isinstance(pv_list, list) else []

    def merged(self) -> dict[str, Any]:
        """All three payloads flattened, later sources winning."""
        return {**self.summary, **self.data, **self.detail}


@dataclass(slots=True)
class StationData:
    """Everything known about a single plant."""

    station_id: str
    #: Row from ``/station/overview/searchStation`` merged with ``/station/item/show``.
    info: dict[str, Any] = field(default_factory=dict)
    #: Static plant configuration from ``/station/item/info``.
    config: dict[str, Any] = field(default_factory=dict)
    inverters: dict[str, InverterData] = field(default_factory=dict)
    #: Alarms of this plant's inverters that have not recovered yet.
    active_alarms: list[dict[str, Any]] = field(default_factory=list)
    #: Most recent alarm of the account, recovered or not.
    latest_alarm: dict[str, Any] | None = None
    #: Isolation and recurrence analysis over the recent alarm history.
    alarm_stats: AlarmStats = field(default_factory=AlarmStats)

    @property
    def name(self) -> str:
        """Plant name as shown in the app."""
        return str(self.info.get("name") or f"Plant {self.station_id}")


class RockcoreCoordinator(DataUpdateCoordinator[dict[str, StationData]]):
    """Poll the RC-C cloud and expose plants and inverters."""

    config_entry: RockcoreConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RockcoreConfigEntry,
        client: RockcoreClient,
        update_interval: timedelta,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.client = client
        self._alarm_error_logged = False

    #: Local mode raises (only the alarm entities go unavailable); cloud mode
    #: keeps the previous alarms so the readings stay up.
    _raise_alarm_errors = False

    async def _async_update_data(self) -> dict[str, StationData]:
        """Fetch plants, their inverters and the live values of each inverter."""
        try:
            return await self._async_fetch()
        except RockcoreAuthError as err:
            # Surfaced to the user as a re-auth flow instead of a retry loop:
            # the backend locks the account after ten bad passwords.
            raise ConfigEntryAuthFailed(str(err)) from err
        except RockcoreError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_fetch(self) -> dict[str, StationData]:
        stations_raw = await self.client.async_get_stations()
        if not stations_raw:
            raise UpdateFailed("The account has no plants")

        stations: dict[str, StationData] = {}
        for raw in stations_raw:
            station_id = str(raw.get("id") or raw.get("orgId") or "")
            if not station_id:
                continue
            stations[station_id] = StationData(station_id=station_id, info=dict(raw))

        # Per plant: the live summary plus the inverter roster. The search
        # endpoint is the one the app's home screen uses, so it wins on the
        # fields both return (notably installCapacity, which /show reports as
        # the declared array size rather than the sum of the inverters).
        async def _load_station(station: StationData) -> None:
            show, devices = await asyncio.gather(
                self.client.async_get_station(station.station_id),
                self.client.async_get_station_devices(station.station_id),
            )
            station.info = {**show, **station.info}
            for row in devices:
                org_id = str(row.get("orgId") or "")
                if not org_id:
                    continue
                station.inverters[org_id] = InverterData(org_id=org_id, summary=dict(row))

        await asyncio.gather(*(_load_station(station) for station in stations.values()))

        # Per inverter: energy counters and live electrical values.
        async def _load_inverter(inverter: InverterData) -> None:
            data, detail = await asyncio.gather(
                self.client.async_get_device_data(inverter.org_id),
                self.client.async_get_device_detail(inverter.org_id),
            )
            inverter.data = data
            inverter.detail = detail

        await asyncio.gather(
            *(
                _load_inverter(inverter)
                for station in stations.values()
                for inverter in station.inverters.values()
            )
        )

        await self._async_load_alarms(stations)
        return stations

    async def _async_load_alarms(self, stations: dict[str, StationData]) -> None:
        """Attach the open alarms to the plants and inverters they belong to.

        Alarms are listed per account, not per plant, so they are bucketed here
        by device. The plant's ``isAlarm`` flag is deliberately ignored: it stays
        false even while alarms are open, so it never reflected reality.
        """
        try:
            active, latest, recent = await asyncio.gather(
                self.client.async_get_active_alarms(),
                self.client.async_get_latest_alarm(),
                self.client.async_get_recent_alarms(ALARM_HISTORY_DAYS),
            )
        except RockcoreAuthError:
            raise
        except RockcoreError as err:
            if self._raise_alarm_errors:
                raise
            # Cloud mode: the readings must not go down with the alarm list.
            if not self._alarm_error_logged:
                _LOGGER.warning("Could not list the alarms, keeping the last ones: %s", err)
                self._alarm_error_logged = True
            self._keep_previous_alarms(stations)
            return
        self._alarm_error_logged = False

        # An alarm carries the device UUID and the serial, never the numeric id.
        by_mdm: dict[str, InverterData] = {}
        by_serial: dict[str, InverterData] = {}
        for station in stations.values():
            for inverter in station.inverters.values():
                inverter.active_alarms = []
                if mdm := inverter.mdm_id:
                    by_mdm[mdm] = inverter
                by_serial[inverter.serial] = inverter
            station.active_alarms = []
            station.latest_alarm = latest

        owners: dict[str, StationData] = {
            org_id: station
            for station in stations.values()
            for org_id in station.inverters
        }

        unmatched = 0
        for alarm in active:
            device_id = alarm.get("deviceId")
            name = alarm.get("deviceName")
            inverter = by_mdm.get(str(device_id)) if device_id else None
            if inverter is None and name:
                inverter = by_serial.get(str(name))
            if inverter is None:
                unmatched += 1
                continue
            inverter.active_alarms.append(alarm)
            if station := owners.get(inverter.org_id):
                station.active_alarms.append(alarm)

        if unmatched:
            _LOGGER.debug("%s open alarm(s) did not match a known inverter", unmatched)

        self._score_alarms(stations, recent)

    def _keep_previous_alarms(self, stations: dict[str, StationData]) -> None:
        """Copy the alarms of the previous cycle (empty the first time)."""
        previous = self.data or {}
        for station_id, station in stations.items():
            old = previous.get(station_id)
            if old is None:
                continue
            station.active_alarms = old.active_alarms
            station.latest_alarm = old.latest_alarm
            station.alarm_stats = old.alarm_stats
            for org_id, inverter in station.inverters.items():
                if old_inv := old.inverters.get(org_id):
                    inverter.active_alarms = old_inv.active_alarms
                    inverter.alarm_stats = old_inv.alarm_stats

    @staticmethod
    def _score_alarms(
        stations: dict[str, StationData], recent: list[dict[str, Any]]
    ) -> None:
        """Rank each inverter against its peers by isolated, recurrent alarms.

        The analysis runs per plant so the fleet a unit is compared against is
        the one it shares a grid event with.
        """
        for station in stations.values():
            by_serial = {
                inverter.serial: inverter for inverter in station.inverters.values()
            }
            station.alarm_stats = compute_alarm_stats(
                recent,
                by_serial,
                window=ALARM_COINCIDENCE_WINDOW,
                recent_days=ALARM_RECENT_DAYS,
                recent_days_min=ALARM_RECENT_DAYS_MIN,
            )
            for serial, inverter in by_serial.items():
                inverter.alarm_stats = station.alarm_stats.per_device.get(
                    serial, DeviceAlarmStats()
                )

    async def async_load_station_config(self) -> None:
        """Fetch the static plant configuration once, for device metadata."""
        if not self.data:
            return
        for station in self.data.values():
            try:
                station.config = await self.client.async_get_station_info(station.station_id)
            except RockcoreError as err:  # non-fatal, only used for extra attributes
                _LOGGER.debug("Could not load config of plant %s: %s", station.station_id, err)


class AlarmCoordinator(RockcoreCoordinator):
    """Local mode: the cloud is only asked for alarms, the plant comes from the roster.

    The data is pre-filled from the roster so the alarm entities can be built
    even when the first poll fails; they then stay unavailable until the cloud
    answers, while every local reading keeps working.
    """

    _raise_alarm_errors = True

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RockcoreConfigEntry,
        client: RockcoreClient,
        roster: Roster,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(hass, config_entry, client, ALARM_SCAN_INTERVAL)
        self.roster = roster
        self.data = self._build()
        # Alarm entities stay unavailable until the first poll answers.
        self.last_update_success = False

    def _build(self) -> dict[str, StationData]:
        stations: dict[str, StationData] = {}
        for item in self.roster.stations:
            station = StationData(station_id=item.station_id, info={"name": item.name})
            for inv in item.inverters:
                rows = inv.as_cloud_rows()
                station.inverters[inv.org_id] = InverterData(
                    org_id=inv.org_id, summary=rows["summary"], data=rows["data"]
                )
            stations[item.station_id] = station
        return stations

    async def _async_fetch(self) -> dict[str, StationData]:
        stations = self._build()
        await self._async_load_alarms(stations)
        return stations
