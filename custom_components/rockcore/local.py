"""Local data source: readings mirrored by the MQTT proxy.

The ``rockcore-mqtt-proxy`` sits between the Wi-Fi modules and the cloud and
republishes every PUBLISH, unchanged, on the Home Assistant MQTT broker. This
hub subscribes to the upstream topic, maps the client id of the topic to an
inverter of the roster, keeps the last value of every key with the time it
arrived, feeds the energy accumulator and tells the entities.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import asyncio
import contextlib
import json
import logging
from typing import Any

from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .api import RockcoreClient, RockcoreError
from .const import (
    DOMAIN,
    LOCAL_REFINE_DELAY,
    LOCAL_REFRESH_INTERVAL,
    PROXY_STATUS_TOPIC,
)
from .energy import RESULT_IMPLAUSIBLE, EnergyAccumulator
from .local_protocol import (
    INPUT_COUNT,
    KIND_BOOT,
    KIND_UNKNOWN,
    TOPIC_SUBSCRIBE,
    as_number,
    classify,
    client_id_from_topic,
    input_key,
    parse_payload,
)
from .roster import Roster, RosterInverter
from .storage import SharedStore

_LOGGER = logging.getLogger(__name__)

#: Listener signature: the org id of the inverter that changed, or None for all.
type HubListener = Callable[[str | None], None]


@dataclass(slots=True)
class InverterState:
    """What the hub knows about one inverter."""

    info: RosterInverter
    #: key -> (value, time received)
    values: dict[str, tuple[Any, datetime]] = field(default_factory=dict)
    last_message: datetime | None = None
    last_kind: str | None = None
    messages: int = 0
    firmware: str | None = None
    nominal_power: float | None = None

    def value(self, key: str, max_age: timedelta | None, now: datetime) -> Any:
        """Last value of ``key``, or None when missing or older than ``max_age``."""
        item = self.values.get(key)
        if item is None:
            return None
        value, when = item
        if max_age is not None and now - when > max_age:
            return None
        return value

    def fresh(self, max_age: timedelta, now: datetime) -> bool:
        """Whether a message arrived within ``max_age``."""
        return self.last_message is not None and now - self.last_message <= max_age


class LocalHub:
    """Listen to the proxied MQTT messages of every inverter of an entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        roster: Roster,
        energy: EnergyAccumulator,
        energy_store: SharedStore,
        client: RockcoreClient | None,
    ) -> None:
        """Initialise; nothing is subscribed until :meth:`async_start`."""
        self.hass = hass
        self.entry_id = entry_id
        self.roster = roster
        self.energy = energy
        self._energy_store = energy_store
        self._client = client
        self.inverters: dict[str, InverterState] = {
            inv.org_id: InverterState(info=inv, firmware=inv.firmware)
            for inv in roster.inverters()
        }
        self._restore_values()
        self._by_client_id = {inv.client_id: inv.org_id for inv in roster.inverters()}
        self._listeners: list[HubListener] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._refine_pending: dict[str, CALLBACK_TYPE] = {}
        self._refine_tasks: set[asyncio.Task[None]] = set()
        self._refine_attempts: dict[str, int] = {}
        self._stopped = False
        self._unknown_clients: set[str] = set()
        self.proxy_status: Any = None

    # -- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Subscribe to the proxied topics and start the availability timer."""
        self._unsubs.append(
            await mqtt.async_subscribe(
                self.hass, TOPIC_SUBSCRIBE, self._async_message, qos=0, encoding=None
            )
        )
        self._unsubs.append(
            await mqtt.async_subscribe(
                self.hass, PROXY_STATUS_TOPIC, self._async_proxy_status, qos=0
            )
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._async_tick, LOCAL_REFRESH_INTERVAL)
        )

    async def async_stop(self) -> None:
        """Unsubscribe, cancel pending work and save the energy now."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for cancel in self._refine_pending.values():
            cancel()
        self._refine_pending.clear()
        tasks = list(self._refine_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._save_energy()
        self._stopped = True
        await self._energy_store.async_save_now()

    # -- listeners ---------------------------------------------------------

    @callback
    def async_add_listener(self, listener: HubListener) -> CALLBACK_TYPE:
        """Call ``listener`` on every message and on every availability tick."""
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def _notify(self, org_id: str | None) -> None:
        for listener in list(self._listeners):
            listener(org_id)

    @callback
    def _async_tick(self, _now: datetime) -> None:
        self._notify(None)

    def last_seen(self, org_id: str | None = None) -> float | None:
        """Epoch seconds of the last local message (of any inverter for None),
        as persisted with the energy, so it survives restarts."""
        if org_id is not None:
            return self.energy.last_seen.get(org_id)
        values = [
            self.energy.last_seen[org] for org in self.inverters if org in self.energy.last_seen
        ]
        return max(values) if values else None

    def power_is_off(self, last_seen: float | None) -> bool:
        """Whether a stale power reading should read 0 rather than unavailable.

        True at night, when the last message predates the most recent sunrise
        (the modules have not woken up yet this morning), or when no message
        was ever recorded.
        """
        if last_seen is None:
            return True
        sun = self.hass.states.get("sun.sun")
        if sun is None:
            return False
        if sun.state == "below_horizon":
            return True
        next_rising = sun.attributes.get("next_rising")
        if next_rising is None:
            return False
        if isinstance(next_rising, datetime):
            rising = next_rising
        else:
            rising = dt_util.parse_datetime(str(next_rising))
        if rising is None:
            return False
        last_rising = rising - timedelta(days=1)
        return last_seen < last_rising.timestamp()

    def is_night(self) -> bool:
        """Whether the sun is below the horizon (the modules switch off with the panels)."""
        sun = self.hass.states.get("sun.sun")
        return sun is not None and sun.state == "below_horizon"

    # -- messages ----------------------------------------------------------

    @callback
    def _async_proxy_status(self, msg: Any) -> None:
        payload = msg.payload
        try:
            self.proxy_status = json.loads(payload)
        except (TypeError, ValueError):
            self.proxy_status = payload

    @callback
    def _async_message(self, msg: Any) -> None:
        client_id = client_id_from_topic(msg.topic)
        if client_id is None:
            return
        org_id = self._by_client_id.get(client_id)
        if org_id is None:
            if client_id not in self._unknown_clients:
                self._unknown_clients.add(client_id)
                _LOGGER.info(
                    "Ignoring MQTT messages of module %s: it is not an inverter of this account",
                    client_id,
                )
            return
        payload = msg.payload
        if isinstance(payload, str):
            payload = payload.encode()
        documents = parse_payload(payload)
        if not documents:
            _LOGGER.debug("No usable document from %s: %r", client_id, payload[:80])
            return
        for values in documents:
            self.handle_values(org_id, values)
        self.energy.last_seen[org_id] = dt_util.utcnow().timestamp()
        self._save_energy()
        self._notify(org_id)

    def _restore_values(self) -> None:
        """Bring back the readings saved before a reload or restart, with their age."""
        for org_id, values in self.energy.last_values.items():
            state = self.inverters.get(org_id)
            if state is None:
                continue
            for key, (value, when) in values.items():
                state.values[key] = (value, dt_util.utc_from_timestamp(when))
            seen = self.energy.last_seen.get(org_id)
            if seen is not None:
                state.last_message = dt_util.utc_from_timestamp(seen)

    @callback
    def handle_values(self, org_id: str, values: dict[str, Any]) -> None:
        """Store one decoded document of an inverter."""
        state = self.inverters[org_id]
        received = dt_util.utcnow()
        kind = classify(values)
        saved = self.energy.last_values.setdefault(org_id, {})
        for key, value in values.items():
            state.values[key] = (value, received)
            if isinstance(value, (int, float, str)) and not isinstance(value, bool):
                saved[key] = [value, received.timestamp()]
        state.last_message = received
        state.messages += 1
        if kind != KIND_UNKNOWN:
            state.last_kind = kind

        if kind == KIND_BOOT:
            self._handle_boot(state, values)
        if "p6" in values or any(input_key(i, 3) in values for i in range(1, INPUT_COUNT + 1)):
            self._handle_energy(state, values)

    def _handle_boot(self, state: InverterState, values: dict[str, Any]) -> None:
        nominal = as_number(values.get("g7"))
        if nominal:
            state.nominal_power = nominal
        firmware = values.get("g2")
        if firmware in (None, ""):
            return
        firmware = str(firmware)
        if firmware == state.firmware:
            return
        state.firmware = firmware
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(identifiers={(DOMAIN, f"device_{state.info.org_id}")})
        if device is not None and device.sw_version != firmware:
            registry.async_update_device(device.id, sw_version=firmware)

    def _handle_energy(self, state: InverterState, values: dict[str, Any]) -> None:
        now = dt_util.now()
        info = state.info
        nominal = state.nominal_power or info.nominal_power
        raw = as_number(values.get("p6"))
        if raw is not None:
            result = self.energy.read_ac(info.station_id, info.org_id, raw, now, nominal)
            if result.result == RESULT_IMPLAUSIBLE:
                _LOGGER.warning(
                    "Ignored an implausible lifetime step of inverter %s (p6=%s); re-anchored",
                    info.serial,
                    raw,
                )
            if result.refine_due:
                self._schedule_refine(info.org_id)
        for index in range(1, min(info.pv_inputs, INPUT_COUNT) + 1):
            raw = as_number(values.get(input_key(index, 3)))
            if raw is None:
                continue
            result = self.energy.read_input(info.station_id, info.org_id, index, raw, now)
            if result.result == RESULT_IMPLAUSIBLE:
                _LOGGER.warning(
                    "Ignored an implausible lifetime step of input %s of inverter %s; re-anchored",
                    index,
                    info.serial,
                )
        self._save_energy()

    def _save_energy(self) -> None:
        if self._stopped:
            return
        self._energy_store.set(self.entry_id, self.energy.to_dict())

    # -- cloud anchor refinement ------------------------------------------

    def _schedule_refine(self, org_id: str) -> None:
        if org_id in self._refine_pending or self._stopped:
            return
        if any(task.get_name() == f"rockcore_refine_{org_id}" for task in self._refine_tasks):
            return
        if self._client is None:
            self.energy.give_up_refine(org_id)
            return

        @callback
        def _start(_now: datetime) -> None:
            self._refine_pending.pop(org_id, None)
            if self._stopped:
                return
            task = self.hass.async_create_background_task(
                self.async_refine(org_id), f"rockcore_refine_{org_id}"
            )
            self._refine_tasks.add(task)
            task.add_done_callback(self._refine_tasks.discard)

        self._refine_pending[org_id] = async_call_later(self.hass, LOCAL_REFINE_DELAY, _start)

    async def async_refine(self, org_id: str) -> None:
        """Re-align a cloud energy anchor with the cloud (see energy.py).

        Uses the same sources as the setup anchor: ``/device/data`` for the
        inverter, ``/station/item/show`` merged with ``searchStation`` for the
        plant. A failure is retried on the next p6 reading, three times at most.
        """
        if self._client is None:
            self.energy.give_up_refine(org_id)
            return
        state = self.inverters.get(org_id)
        if state is None:
            return
        station_id = state.info.station_id
        try:
            data, show, stations = await asyncio.gather(
                self._client.async_get_device_data(org_id),
                self._client.async_get_station(station_id),
                self._client.async_get_stations(),
            )
        except RockcoreError as err:
            attempts = self._refine_attempts.get(org_id, 0) + 1
            self._refine_attempts[org_id] = attempts
            _LOGGER.debug("Energy refinement of %s failed (%s/3): %s", org_id, attempts, err)
            if attempts >= 3:
                self.energy.give_up_refine(org_id)
                self._save_energy()
            return
        if self._stopped:
            return
        raw = next(
            (s for s in stations if str(s.get("id") or s.get("orgId") or "") == station_id), {}
        )
        info = {**show, **raw}
        self.energy.refine(
            org_id,
            dt_util.now(),
            _cloud_counters(data),
            _cloud_counters(info) if info else None,
        )
        self._save_energy()
        self._notify(org_id)


def _cloud_counters(raw: dict[str, Any]) -> dict[str, float | None]:
    return {
        "acc": as_number(raw.get("accEnergy")),
        "day": as_number(raw.get("dayEnergy")),
        "month": as_number(raw.get("monthEnergy")),
        "year": as_number(raw.get("yearEnergy")),
    }
