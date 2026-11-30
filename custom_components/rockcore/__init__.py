"""The Rockcore Solar (RC-C) integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .api import RockcoreAuthError, RockcoreClient, RockcoreError
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_SOURCE,
    DEFAULT_SCAN_INTERVAL,
    ENERGY_STORE_KEY,
    LEGACY_SOURCE,
    ROSTER_STORE_KEY,
    SOURCE_LOCAL,
)
from .coordinator import (
    AlarmCoordinator,
    RockcoreConfigEntry,
    RockcoreCoordinator,
    RockcoreData,
)
from .energy import EnergyAccumulator
from .roster import Roster, async_fetch_roster
from .storage import shared_store

_LOGGER = logging.getLogger(__name__)

#: Total time allowed to refresh the roster from the cloud when a cached copy exists.
ROSTER_CACHED_TIMEOUT = 10

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]


def _timezone_offset_hours() -> float:
    """The RC-C app sends the local UTC offset in hours; mirror it.

    ``dt_util.now()`` already resolves to the timezone configured in Home
    Assistant, so this needs nothing from ``hass``.
    """
    offset = dt_util.now().utcoffset()
    if offset is None:
        return 0
    return round(offset.total_seconds() / 3600, 2)


async def async_setup_entry(hass: HomeAssistant, entry: RockcoreConfigEntry) -> bool:
    """Set up Rockcore Solar from a config entry."""
    client = RockcoreClient(
        async_get_clientsession(hass),
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        timezone_offset=_timezone_offset_hours(),
    )

    if entry.options.get(CONF_SOURCE, LEGACY_SOURCE) == SOURCE_LOCAL:
        await _async_setup_local(hass, entry, client)
    else:
        await _async_setup_cloud(hass, entry, client)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_setup_cloud(
    hass: HomeAssistant, entry: RockcoreConfigEntry, client: RockcoreClient
) -> None:
    """Everything from the cloud, polled (the behaviour before 1.3.0)."""
    # The local accumulators stop while the cloud is in charge: drop their AC
    # counters so a later switch back to local anchors on the cloud again.
    energy_store = shared_store(hass, ENERGY_STORE_KEY)
    await energy_store.async_load()
    if stored := energy_store.get(entry.entry_id):
        energy = EnergyAccumulator.from_dict(stored)
        energy.reset_for_cloud()
        energy_store.set(entry.entry_id, energy.to_dict())

    try:
        await client.async_login()
    except RockcoreAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except RockcoreError as err:
        raise ConfigEntryNotReady(str(err)) from err

    seconds = entry.options.get(CONF_SCAN_INTERVAL)
    interval = timedelta(seconds=seconds) if seconds else DEFAULT_SCAN_INTERVAL

    coordinator = RockcoreCoordinator(hass, entry, client, interval)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.async_load_station_config()

    entry.runtime_data = RockcoreData(coordinator=coordinator)


async def _async_setup_local(
    hass: HomeAssistant, entry: RockcoreConfigEntry, client: RockcoreClient
) -> None:
    """Readings from the MQTT proxy; the cloud only for the roster and alarms."""
    # Imported here so cloud-only installs never load the MQTT integration.
    from homeassistant.components import mqtt  # noqa: PLC0415

    from .local import LocalHub  # noqa: PLC0415

    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady(
            "The local data source needs the MQTT integration, which is not set up. "
            "Set up MQTT or switch the data source to cloud in the integration options"
        )

    roster_store = shared_store(hass, ROSTER_STORE_KEY)
    energy_store = shared_store(hass, ENERGY_STORE_KEY)
    await roster_store.async_load()
    await energy_store.async_load()

    cached = roster_store.get(entry.entry_id)
    try:
        # With a cache to fall back on, do not hold the boot up for the cloud.
        async with asyncio.timeout(ROSTER_CACHED_TIMEOUT if cached else None):
            await client.async_login()
            roster = await async_fetch_roster(client)
    except RockcoreAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except (RockcoreError, TimeoutError) as err:
        err = err if isinstance(err, RockcoreError) else RockcoreError("timed out")
        if not cached:
            raise ConfigEntryNotReady(
                f"Cannot reach the Rockcore cloud and no plant list is cached yet: {err}"
            ) from err
        _LOGGER.warning("Rockcore cloud unreachable (%s); using the cached plant list", err)
        roster = Roster.from_dict(cached)
    else:
        if roster.stations:
            roster_store.set(entry.entry_id, roster.to_dict())
    if not roster.stations:
        raise ConfigEntryNotReady("The account has no plants")

    energy = EnergyAccumulator.from_dict(energy_store.get(entry.entry_id))
    if roster.fresh:
        _anchor_energy(energy, roster)
    energy_store.set(entry.entry_id, energy.to_dict())

    coordinator = AlarmCoordinator(hass, entry, client, roster)
    # Not awaited: the alarm entities stay unavailable until the cloud answers.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"rockcore_alarms_{entry.entry_id}"
    )

    hub = LocalHub(hass, entry.entry_id, roster, energy, energy_store, client)
    await hub.async_start()
    entry.runtime_data = RockcoreData(coordinator=coordinator, source=SOURCE_LOCAL, hub=hub)


def _anchor_energy(energy: EnergyAccumulator, roster: Roster) -> None:
    """Seed counters that have no stored state with the cloud counters."""
    now = dt_util.now()
    for station in roster.stations:
        if station.acc_energy is not None:
            energy.anchor_plant_from_cloud(
                station.station_id,
                now,
                acc=station.acc_energy,
                day=station.day_energy,
                month=station.month_energy,
                year=station.year_energy,
            )
        for inv in station.inverters:
            if inv.acc_energy is not None:
                energy.anchor_inverter_from_cloud(
                    station.station_id,
                    inv.org_id,
                    now,
                    acc=inv.acc_energy,
                    day=inv.day_energy,
                    month=inv.month_energy,
                    year=inv.year_energy,
                )


async def async_unload_entry(hass: HomeAssistant, entry: RockcoreConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and entry.runtime_data.hub is not None:
        await entry.runtime_data.hub.async_stop()
    return unloaded


async def _async_update_listener(hass: HomeAssistant, entry: RockcoreConfigEntry) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
