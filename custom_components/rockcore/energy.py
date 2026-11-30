"""Energy accumulator for the local data source.

Nothing here imports Home Assistant, so it can be tested with plain pytest.

The modules report a lifetime counter (``p6``, and ``pa3..pd3`` per PV input)
that is **not** monotonic: it goes back whenever the Wi-Fi module reboots,
which every unit does every 20-80 s at dusk. Exposing it raw would make the
Energy dashboard read each reboot as a meter reset. Instead each counter here
only ever adds the positive steps between two readings:

* first reading after a start (``prev`` unknown): it becomes the anchor;
* the reading went back: re-anchor, nothing is added;
* the step is larger than the hardware could have produced since the previous
  reading (nominal power x elapsed time x 1.5 + 50 Wh): re-anchor and report it;
* otherwise the step is added.

The plant counter adds the steps accepted by its inverters. Day, month and
year are the accumulated value minus the value at the start of the period
(local time), both kept here so a restart in the middle of the day carries on.

All energies are in Wh.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

#: Nominal AC power of an RC8021, used when the module did not report its own.
DEFAULT_INVERTER_NOMINAL_W: Final = 2500.0

#: Upper bound for one PV input (a 2500 W unit has four inputs; panels here
#: peak around 600 W, so 800 W leaves room for bigger ones).
DEFAULT_INPUT_NOMINAL_W: Final = 800.0

PLAUSIBILITY_FACTOR: Final = 1.5
PLAUSIBILITY_MARGIN_WH: Final = 50.0

PERIODS: Final = ("day", "month", "year")

RESULT_ANCHORED: Final = "anchored"
RESULT_ADDED: Final = "added"
RESULT_WENT_BACK: Final = "went_back"
RESULT_IMPLAUSIBLE: Final = "implausible"


def period_keys(now: datetime) -> dict[str, str]:
    """Keys of the current day, month and year for a timezone-aware local time."""
    return {
        "day": now.strftime("%Y-%m-%d"),
        "month": now.strftime("%Y-%m"),
        "year": now.strftime("%Y"),
    }


@dataclass(slots=True)
class Counter:
    """One accumulated counter with the start of its periods."""

    #: Accumulated energy, or None until anchored.
    total: float | None = None
    #: Last raw device reading, or None until the first reading after a start.
    prev: float | None = None
    #: Epoch seconds of that reading.
    prev_ts: float | None = None
    #: period -> [period key, total at the start of the period]
    starts: dict[str, list[Any]] = field(default_factory=dict)

    @property
    def anchored(self) -> bool:
        """Whether this counter has a value."""
        return self.total is not None

    def anchor(
        self, total: float, now: datetime, since_start: dict[str, float] | None = None
    ) -> None:
        """Set the accumulated value; ``since_start`` is the energy of each period."""
        self.total = float(total)
        keys = period_keys(now)
        since_start = since_start or {}
        for period in PERIODS:
            self.starts[period] = [
                keys[period],
                self.total - float(since_start.get(period) or 0.0),
            ]

    def roll_periods(self, now: datetime) -> None:
        """Start a new period with the current total when its key changed."""
        if self.total is None:
            return
        keys = period_keys(now)
        for period in PERIODS:
            start = self.starts.get(period)
            if start is None or start[0] != keys[period]:
                self.starts[period] = [keys[period], self.total]

    def shift(self, amount: float, now: datetime) -> None:
        """Add energy that belongs to no period (e.g. a new inverter's anchor)."""
        if self.total is None:
            self.anchor(0.0, now)
        self.roll_periods(now)
        self.total = float(self.total or 0.0) + amount
        for start in self.starts.values():
            start[1] = float(start[1]) + amount

    def add(self, delta: float, now: datetime) -> None:
        """Add accepted energy, rolling the periods over first."""
        if self.total is None:
            self.total = 0.0
        self.roll_periods(now)
        self.total += delta

    def period(self, period: str, now: datetime) -> float | None:
        """Energy of the current period (0 when the period has not seen a reading)."""
        if self.total is None:
            return None
        start = self.starts.get(period)
        if start is None or start[0] != period_keys(now)[period]:
            return 0.0
        return max(0.0, self.total - float(start[1]))

    def read(self, raw: float, now: datetime, nominal_w: float) -> tuple[str, float]:
        """Apply a raw lifetime reading. Returns (result, accepted delta).

        An unanchored counter is anchored at the raw value itself.
        """
        ts = now.timestamp()
        raw = float(raw)
        if self.total is None:
            self.anchor(raw, now)
            self.prev, self.prev_ts = raw, ts
            return RESULT_ANCHORED, 0.0
        if self.prev is None:
            self.prev, self.prev_ts = raw, ts
            return RESULT_ANCHORED, 0.0
        delta = raw - self.prev
        elapsed_h = max(0.0, ts - (self.prev_ts or ts)) / 3600
        self.prev, self.prev_ts = raw, ts
        if delta < 0:
            return RESULT_WENT_BACK, 0.0
        limit = nominal_w * elapsed_h * PLAUSIBILITY_FACTOR + PLAUSIBILITY_MARGIN_WH
        if delta > limit:
            return RESULT_IMPLAUSIBLE, 0.0
        self.add(delta, now)
        return RESULT_ADDED, delta

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "total": self.total,
            "prev": self.prev,
            "prev_ts": self.prev_ts,
            "starts": {period: list(value) for period, value in self.starts.items()},
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Counter:
        """Restore from storage."""
        raw = raw or {}
        return cls(
            total=raw.get("total"),
            prev=raw.get("prev"),
            prev_ts=raw.get("prev_ts"),
            starts={
                str(period): list(value)
                for period, value in (raw.get("starts") or {}).items()
                if isinstance(value, (list, tuple)) and len(value) == 2
            },
        )


@dataclass(slots=True)
class InverterEnergy:
    """Counters of one microinverter."""

    station_id: str
    ac: Counter = field(default_factory=Counter)
    inputs: dict[int, Counter] = field(default_factory=dict)
    #: The anchor came from the cloud and may be refined once (see accumulator).
    cloud_anchor: bool = False
    refined: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "station_id": self.station_id,
            "ac": self.ac.to_dict(),
            "inputs": {str(index): c.to_dict() for index, c in self.inputs.items()},
            "cloud_anchor": self.cloud_anchor,
            "refined": self.refined,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> InverterEnergy:
        """Restore from storage."""
        return cls(
            station_id=str(raw.get("station_id") or ""),
            ac=Counter.from_dict(raw.get("ac")),
            inputs={
                int(index): Counter.from_dict(value)
                for index, value in (raw.get("inputs") or {}).items()
            },
            cloud_anchor=bool(raw.get("cloud_anchor")),
            refined=bool(raw.get("refined")),
        )


@dataclass(slots=True)
class ReadingResult:
    """Outcome of one lifetime reading."""

    result: str
    delta: float
    #: The inverter is still on an unrefined cloud anchor: the caller should
    #: refine it from the cloud (see :meth:`EnergyAccumulator.refine`).
    refine_due: bool = False


class EnergyAccumulator:
    """Accumulated energy of every inverter and plant of one config entry."""

    def __init__(self) -> None:
        """Start empty."""
        self.inverters: dict[str, InverterEnergy] = {}
        self.plants: dict[str, Counter] = {}
        #: Whether each plant counter came from the cloud (else: sum of inverters).
        self.plant_cloud_anchor: dict[str, bool] = {}
        #: Epoch seconds of the last local message of each inverter.
        self.last_seen: dict[str, float] = {}
        #: Last value of every key of each inverter: org_id -> key -> [value, epoch s].
        #: Restored on start so a reload or restart does not blank the readings
        #: (p5 only arrives every ~10 min) while they are still within their max age.
        self.last_values: dict[str, dict[str, list[Any]]] = {}

    # -- anchoring ---------------------------------------------------------

    def has_inverter(self, org_id: str) -> bool:
        """Whether this inverter has an anchored AC counter."""
        inverter = self.inverters.get(org_id)
        return inverter is not None and inverter.ac.anchored

    def has_plant(self, station_id: str) -> bool:
        """Whether this plant has an anchored counter."""
        plant = self.plants.get(station_id)
        return plant is not None and plant.anchored

    def anchor_inverter_from_cloud(
        self,
        station_id: str,
        org_id: str,
        now: datetime,
        *,
        acc: float,
        day: float | None = None,
        month: float | None = None,
        year: float | None = None,
    ) -> bool:
        """Anchor an inverter that has no stored state on the cloud counters.

        Returns False (and changes nothing) when it is already anchored.
        """
        if self.has_inverter(org_id):
            return False
        inverter = self.inverters.setdefault(org_id, InverterEnergy(station_id=station_id))
        inverter.station_id = station_id
        inverter.ac.anchor(acc, now, {"day": day, "month": month, "year": year})
        inverter.ac.prev = None
        inverter.cloud_anchor = True
        inverter.refined = False
        if not self.plant_cloud_anchor.get(station_id):
            self.plants.setdefault(station_id, Counter()).shift(float(acc), now)
        return True

    def anchor_plant_from_cloud(
        self,
        station_id: str,
        now: datetime,
        *,
        acc: float,
        day: float | None = None,
        month: float | None = None,
        year: float | None = None,
    ) -> bool:
        """Anchor a plant that has no stored state on the cloud counters."""
        if self.has_plant(station_id):
            return False
        plant = self.plants.setdefault(station_id, Counter())
        plant.anchor(acc, now, {"day": day, "month": month, "year": year})
        self.plant_cloud_anchor[station_id] = True
        return True

    # -- readings ----------------------------------------------------------

    def _inverter(self, station_id: str, org_id: str) -> InverterEnergy:
        inverter = self.inverters.get(org_id)
        if inverter is None:
            inverter = self.inverters[org_id] = InverterEnergy(station_id=station_id)
        return inverter

    def read_ac(
        self,
        station_id: str,
        org_id: str,
        raw: float,
        now: datetime,
        nominal_w: float = DEFAULT_INVERTER_NOMINAL_W,
    ) -> ReadingResult:
        """Apply a ``p6`` reading of an inverter and propagate it to its plant."""
        inverter = self._inverter(station_id, org_id)
        was_anchored = inverter.ac.anchored
        result, delta = inverter.ac.read(raw, now, nominal_w)
        if not was_anchored:
            # Anchored on the raw p6 (no stored state, no fresh cloud anchor).
            # Still refine once: if the cloud answers later, the total becomes
            # max(raw, cloud) instead of staying on the module's own counter.
            inverter.cloud_anchor = True
            inverter.refined = False

        plant = self.plants.setdefault(station_id, Counter())
        if not was_anchored and not self.plant_cloud_anchor.get(station_id):
            # No cloud anchor for the plant: it is the sum of its inverters.
            plant.shift(inverter.ac.total or 0.0, now)
        elif delta:
            plant.add(delta, now)
        else:
            plant.roll_periods(now)
        inverter.ac.roll_periods(now)

        return ReadingResult(result, delta, self.refine_due(org_id))

    def read_input(
        self,
        station_id: str,
        org_id: str,
        index: int,
        raw: float,
        now: datetime,
        nominal_w: float = DEFAULT_INPUT_NOMINAL_W,
    ) -> ReadingResult:
        """Apply a ``pN3`` reading (lifetime Wh of one PV input)."""
        inverter = self._inverter(station_id, org_id)
        counter = inverter.inputs.setdefault(index, Counter())
        result, delta = counter.read(raw, now, nominal_w)
        return ReadingResult(result, delta)

    def refine_due(self, org_id: str) -> bool:
        """Whether an inverter still waits for its cloud refinement."""
        inverter = self.inverters.get(org_id)
        return inverter is not None and inverter.cloud_anchor and not inverter.refined

    def refine(
        self,
        org_id: str,
        now: datetime,
        inverter_counters: dict[str, float | None],
        plant_counters: dict[str, float | None] | None = None,
    ) -> None:
        """Re-align a cloud-anchored inverter (and its plant) with the cloud.

        Called a minute after the first local reading, when the cloud has
        processed the same messages the proxy relayed. Each counter goes to the
        larger of its own total and the cloud's ``acc`` (never lower), and the
        period starts are re-derived from the cloud's ``day``/``month``/``year``
        (only those the cloud reported). That also covers an inverter whose
        first local message arrives days after the anchor: "today" then comes
        from the cloud instead of accumulating every day in between.
        """
        inverter = self.inverters.get(org_id)
        if inverter is None or inverter.refined:
            return
        _realign(inverter.ac, now, inverter_counters)
        if plant_counters is not None:
            plant = self.plants.get(inverter.station_id)
            if plant is not None and plant.anchored:
                _realign(plant, now, plant_counters)
        inverter.refined = True

    def reset_for_cloud(self) -> None:
        """Prepare the counters for a stretch on the cloud source.

        Nothing is counted locally meanwhile, so every total and period start
        is kept and only the previous readings are forgotten. Every inverter
        and plant is marked as cloud-anchored and unrefined: back on local, the
        first p6 only anchors ``prev`` and triggers a refinement, which lifts
        the totals to the cloud's (never lower).
        """
        for inverter in self.inverters.values():
            inverter.ac.prev = None
            inverter.ac.prev_ts = None
            inverter.cloud_anchor = True
            inverter.refined = False
            for counter in inverter.inputs.values():
                counter.prev = None
                counter.prev_ts = None
        for station_id in self.plants:
            self.plant_cloud_anchor[station_id] = True

    def give_up_refine(self, org_id: str) -> None:
        """Stop trying to refine an inverter (the cloud did not answer)."""
        inverter = self.inverters.get(org_id)
        if inverter is not None:
            inverter.refined = True

    # -- values ------------------------------------------------------------

    def inverter_energy(self, org_id: str, period: str | None, now: datetime) -> float | None:
        """AC energy of an inverter: lifetime (``period=None``) or a period."""
        inverter = self.inverters.get(org_id)
        if inverter is None:
            return None
        if period is None:
            return inverter.ac.total
        return inverter.ac.period(period, now)

    def input_energy(self, org_id: str, index: int) -> float | None:
        """Lifetime energy of one PV input."""
        inverter = self.inverters.get(org_id)
        if inverter is None or index not in inverter.inputs:
            return None
        return inverter.inputs[index].total

    def plant_energy(self, station_id: str, period: str | None, now: datetime) -> float | None:
        """Energy of a plant: lifetime (``period=None``) or a period."""
        plant = self.plants.get(station_id)
        if plant is None:
            return None
        if period is None:
            return plant.total
        return plant.period(period, now)

    # -- storage -----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "inverters": {org_id: inv.to_dict() for org_id, inv in self.inverters.items()},
            "plants": {sid: plant.to_dict() for sid, plant in self.plants.items()},
            "plant_cloud_anchor": dict(self.plant_cloud_anchor),
            "last_seen": dict(self.last_seen),
            "last_values": {org: dict(vals) for org, vals in self.last_values.items()},
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> EnergyAccumulator:
        """Restore from storage. After a restart every ``prev`` is kept, so the
        first reading after the restart is compared against the last one seen."""
        acc = cls()
        raw = raw or {}
        acc.inverters = {
            str(org_id): InverterEnergy.from_dict(value)
            for org_id, value in (raw.get("inverters") or {}).items()
        }
        acc.plants = {
            str(sid): Counter.from_dict(value) for sid, value in (raw.get("plants") or {}).items()
        }
        acc.plant_cloud_anchor = {
            str(sid): bool(value) for sid, value in (raw.get("plant_cloud_anchor") or {}).items()
        }
        acc.last_seen = {
            str(org_id): float(value)
            for org_id, value in (raw.get("last_seen") or {}).items()
            if isinstance(value, (int, float))
        }
        acc.last_values = {
            str(org_id): {
                str(key): [item[0], float(item[1])]
                for key, item in (values or {}).items()
                if isinstance(item, (list, tuple)) and len(item) == 2
                and isinstance(item[1], (int, float))
            }
            for org_id, values in (raw.get("last_values") or {}).items()
            if isinstance(values, dict)
        }
        return acc


def _realign(counter: Counter, now: datetime, cloud: dict[str, float | None]) -> None:
    """Raise a counter to the cloud lifetime and re-derive its periods.

    The total never goes down. For each period the cloud reported (a value
    above 0), the period becomes the cloud's value clamped between what it
    already was and that plus the jump of the total: it never decreases and
    never grows more than the total did. So a stale ``dayEnergy`` from
    yesterday just after midnight adds at most the (small) jump, while an
    inverter that reaches the proxy days later gets the cloud's day.
    """
    old_total = float(counter.total or 0.0)
    acc = cloud.get("acc")
    new_total = max(old_total, float(acc)) if acc is not None else old_total
    jump = new_total - old_total
    befores = {period: counter.period(period, now) or 0.0 for period in PERIODS}
    counter.total = new_total
    keys = period_keys(now)
    for period in PERIODS:
        before = befores[period]
        value = cloud.get(period)
        if value is None or float(value) <= 0:
            # Not reported (or a spurious zero): the period keeps its value.
            counter.starts[period] = [keys[period], new_total - before]
            continue
        target = min(max(float(value), before), before + jump)
        counter.starts[period] = [keys[period], new_total - target]
