"""Plant and inverter roster for the local data source.

The modules only say who they are (the client id in the MQTT topic). Names,
numeric ids, models and the plant layout come from the cloud once at setup
and are cached, so Home Assistant can start while the cloud is unreachable.
The cloud energy counters fetched with it seed the local accumulator the
first time (see :mod:`.energy`); they are only used when freshly fetched.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from typing import Any

from .api import RockcoreClient
from .local_protocol import INPUT_COUNT, as_number, client_id_for_serial

DEFAULT_NOMINAL_POWER = 2500.0


@dataclass(slots=True)
class RosterInverter:
    """One microinverter."""

    org_id: str
    serial: str
    station_id: str
    mdm_id: str | None = None
    name: str | None = None
    model: str | None = None
    firmware: str | None = None
    nominal_power: float = DEFAULT_NOMINAL_POWER
    pv_inputs: int = INPUT_COUNT
    #: Cloud counters (Wh) at fetch time, for the first energy anchor.
    acc_energy: float | None = None
    day_energy: float | None = None
    month_energy: float | None = None
    year_energy: float | None = None

    @property
    def client_id(self) -> str:
        """MQTT client id of the module."""
        return client_id_for_serial(self.serial)

    def as_cloud_rows(self) -> dict[str, dict[str, Any]]:
        """Shape the alarm coordinator expects (``InverterData`` payloads)."""
        summary = {"orgId": self.org_id, "sn": self.serial, "name": self.name or self.serial}
        if self.mdm_id:
            summary["devMdmId"] = self.mdm_id
        data: dict[str, Any] = {}
        if self.model:
            data["model"] = self.model
        if self.firmware:
            data["otaVersion"] = self.firmware
        return {"summary": summary, "data": data}


@dataclass(slots=True)
class RosterStation:
    """One plant."""

    station_id: str
    name: str
    #: Installed capacity in kW.
    install_capacity: float | None = None
    #: Lifetime CO2 avoided (tonnes) and energy (Wh) reported by the cloud,
    #: whose ratio converts the local energy into CO2.
    save_carbon: float | None = None
    acc_energy: float | None = None
    day_energy: float | None = None
    month_energy: float | None = None
    year_energy: float | None = None
    inverters: list[RosterInverter] = field(default_factory=list)

    @property
    def co2_kg_per_wh(self) -> float | None:
        """Kilograms of CO2 avoided per Wh, as the cloud computes it."""
        if not self.save_carbon or not self.acc_energy:
            return None
        return self.save_carbon * 1000 / self.acc_energy


@dataclass(slots=True)
class Roster:
    """Every plant of an account."""

    stations: list[RosterStation] = field(default_factory=list)
    #: True when fetched from the cloud during this setup (not the cache).
    fresh: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the cache."""
        return {"stations": [asdict(station) for station in self.stations]}

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Roster:
        """Restore from the cache."""
        stations = []
        for item in (raw or {}).get("stations") or []:
            item = dict(item)
            inverters = [RosterInverter(**inv) for inv in item.pop("inverters", []) or []]
            stations.append(RosterStation(**item, inverters=inverters))
        return cls(stations=stations, fresh=False)

    def inverters(self) -> list[RosterInverter]:
        """Every inverter of every plant."""
        return [inv for station in self.stations for inv in station.inverters]


def _text(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


async def async_fetch_roster(client: RockcoreClient) -> Roster:
    """Read the plants, their inverters and the cloud energy counters."""
    roster = Roster(fresh=True)
    for raw in await client.async_get_stations():
        station_id = str(raw.get("id") or raw.get("orgId") or "")
        if not station_id:
            continue
        show, devices = await asyncio.gather(
            client.async_get_station(station_id),
            client.async_get_station_devices(station_id),
        )
        # searchStation wins on the fields both return, as in cloud mode.
        info = {**show, **raw}
        station = RosterStation(
            station_id=station_id,
            name=str(info.get("name") or f"Plant {station_id}"),
            install_capacity=as_number(info.get("installCapacity")),
            save_carbon=as_number(info.get("saveCarbonNum")),
            acc_energy=as_number(info.get("accEnergy")),
            day_energy=as_number(info.get("dayEnergy")),
            month_energy=as_number(info.get("monthEnergy")),
            year_energy=as_number(info.get("yearEnergy")),
        )
        rows = [row for row in devices if row.get("orgId")]
        datas = await asyncio.gather(
            *(client.async_get_device_data(str(row["orgId"])) for row in rows)
        )
        for row, data in zip(rows, datas, strict=True):
            org_id = str(row["orgId"])
            serial = str(row.get("sn") or data.get("sn") or row.get("name") or org_id)
            station.inverters.append(
                RosterInverter(
                    org_id=org_id,
                    serial=serial,
                    station_id=station_id,
                    mdm_id=_text(row.get("devMdmId") or data.get("devMdmId")),
                    name=_text(row.get("name") or data.get("name")) or serial,
                    model=_text(data.get("model")),
                    firmware=_text(data.get("otaVersion")),
                    nominal_power=as_number(data.get("powerType")) or DEFAULT_NOMINAL_POWER,
                    acc_energy=as_number(data.get("accEnergy")),
                    day_energy=as_number(data.get("dayEnergy", row.get("energy"))),
                    month_energy=as_number(data.get("monthEnergy")),
                    year_energy=as_number(data.get("yearEnergy")),
                )
            )
        roster.stations.append(station)
    return roster
