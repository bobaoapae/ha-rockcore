"""Behaviour added after the review of 1.3.0."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.rockcore.api import (
    RockcoreClient,
    RockcoreConnectionError,
    RockcoreError,
)
from custom_components.rockcore.const import ENERGY_STORE_KEY
from custom_components.rockcore.sensor import (
    RockcoreLocalInverterSensor,
    RockcoreLocalStationSensor,
)
from custom_components.rockcore.storage import shared_store

from .conftest import STATION_ID, make_entry
from .conftest import setup as _setup
from .test_local import LIVE, ORG, TOPIC, _doc, energy_doc, state


async def test_switch_cloud_and_back_with_cached_roster_never_drops(
    hass: HomeAssistant, mqtt_mock: Any, cloud: Any, freezer: FrozenDateTimeFactory
) -> None:
    entry = make_entry({"source": "local"})
    await _setup(hass, entry)
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809688))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)

    # To cloud: totals kept, only the previous readings forgotten.
    hass.config_entries.async_update_entry(entry, options={"source": "cloud"})
    await hass.async_block_till_done(wait_background_tasks=True)
    stored = shared_store(hass, ENERGY_STORE_KEY).get(entry.entry_id)
    assert stored["inverters"][ORG]["ac"]["total"] == 824310
    assert stored["inverters"][ORG]["ac"]["prev"] is None
    assert stored["inverters"][ORG]["cloud_anchor"] is True
    assert stored["inverters"][ORG]["refined"] is False
    assert stored["plant_cloud_anchor"][STATION_ID] is True
    assert stored["inverters"][ORG]["inputs"]["1"]["total"] == 191784

    # Back to local with the cloud down: roster from the cache, nothing drops,
    # even though the module's p6 is now lower (it rebooted meanwhile).
    for name in ("async_get_stations", "async_get_device_data", "async_get_station"):
        cloud[name].side_effect = RockcoreConnectionError("down")
    hass.config_entries.async_update_entry(entry, options={"source": "local"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(700000))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)

    # The cloud comes back: the next p6 retries the refinement and lifts the total.
    cloud["async_get_stations"].side_effect = None
    cloud["async_get_station"].side_effect = None
    cloud["async_get_device_data"].side_effect = None
    cloud["async_get_device_data"].return_value = {"accEnergy": "830000", "dayEnergy": 16004}
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(700010))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    # max(824.32 local, 830.0 cloud): the cloud already counted the last step.
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(830.0)


async def test_refine_retries_three_times(
    hass: HomeAssistant,
    mqtt_mock: Any,
    cloud: Any,
    local_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, local_entry)
    cloud["async_get_station"].side_effect = RockcoreConnectionError("down")
    cloud["async_get_device_data"].reset_mock()
    hub = local_entry.runtime_data.hub
    for attempt in range(5):
        freezer.tick(timedelta(minutes=10))
        async_fire_mqtt_message(hass, TOPIC, energy_doc(809588 + attempt * 10))
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud["async_get_device_data"].await_count == 3
    assert not hub.energy.refine_due(ORG)
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.25)


async def test_unload_cancels_pending_refine(
    hass: HomeAssistant,
    mqtt_mock: Any,
    cloud: Any,
    local_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _setup(hass, local_entry)
    gate = asyncio.Event()

    async def _slow(org_id: str) -> dict[str, Any]:
        await gate.wait()
        return {"accEnergy": "999999999"}

    cloud["async_get_device_data"].side_effect = _slow
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    hub = local_entry.runtime_data.hub
    assert hub._refine_tasks  # noqa: SLF001

    store = shared_store(hass, ENERGY_STORE_KEY)
    assert await hass.config_entries.async_unload(local_entry.entry_id)
    await hass.async_block_till_done()
    assert not hub._refine_tasks  # noqa: SLF001
    saved = store.get(local_entry.entry_id)
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert store.get(local_entry.entry_id) is saved
    assert saved["inverters"][ORG]["ac"]["total"] == 824210


def _sun_up(hass: HomeAssistant, next_rising: datetime) -> None:
    hass.states.async_set("sun.sun", "above_horizon", {"next_rising": next_rising.isoformat()})


async def test_power_is_zero_in_the_morning_until_first_message(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    tz = dt_util.get_default_time_zone()
    # Last message at 18:20, after the 18:10 sunset.
    freezer.move_to(datetime(2026, 11, 29, 18, 20, tzinfo=tz))
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    await hass.async_block_till_done()

    # 07:00 next day, sun up since 05:30, module still asleep: 0 W.
    freezer.move_to(datetime(2026, 11, 30, 7, 0, tzinfo=tz))
    _sun_up(hass, datetime(2026, 12, 1, 5, 30, tzinfo=tz))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_pv1_power").state) == 0
    assert float(state(hass, f"{STATION_ID}_power").state) == 0
    assert state(hass, f"{ORG}_pv1_voltage").state == STATE_UNAVAILABLE

    # Message at 09:00, silence until 10:00: unavailable, not 0.
    freezer.move_to(datetime(2026, 11, 30, 9, 0, tzinfo=tz))
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    await hass.async_block_till_done()
    freezer.move_to(datetime(2026, 11, 30, 10, 0, tzinfo=tz))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, f"{ORG}_pv1_power").state == STATE_UNAVAILABLE

    # Without next_rising only below_horizon gives 0.
    hass.states.async_set("sun.sun", "above_horizon", {})
    freezer.move_to(datetime(2026, 12, 1, 7, 0, tzinfo=tz))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, f"{ORG}_pv1_power").state == STATE_UNAVAILABLE


async def test_last_message_survives_reload(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(setup_local.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    freezer.tick(timedelta(minutes=4))
    # A message was recorded after today's sunrise: stale is unavailable, not 0.
    _sun_up(hass, dt_util.utcnow() + timedelta(hours=20))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, f"{ORG}_pv1_power").state == STATE_UNAVAILABLE


async def test_cloud_mode_survives_alarm_failure(hass: HomeAssistant, cloud: Any) -> None:
    alarm = {"deviceId": "dev_b0700214", "deviceName": "012025121208", "alarmLevel": 2,
             "message": "Channel 1 undervoltage", "time": "1795987399300"}  # fmt: skip
    cloud["async_get_active_alarms"].return_value = [alarm]
    entry = make_entry(None)
    await _setup(hass, entry)
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == "on"

    cloud["async_get_active_alarms"].side_effect = RockcoreConnectionError("alarms down")
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.last_update_success
    assert float(state(hass, f"{ORG}_power").state) == 54
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == "on"  # previous cycle


async def test_cloud_mode_first_alarm_failure_is_empty(hass: HomeAssistant, cloud: Any) -> None:
    cloud["async_get_recent_alarms"].side_effect = RockcoreConnectionError("alarms down")
    entry = make_entry(None)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == "off"
    assert float(state(hass, f"{ORG}_power").state) == 54


async def test_setup_does_not_wait_for_alarms(
    hass: HomeAssistant, mqtt_mock: Any, cloud: Any, local_entry: MockConfigEntry
) -> None:
    gate = asyncio.Event()

    async def _slow() -> list[Any]:
        await gate.wait()
        return []

    cloud["async_get_active_alarms"].side_effect = _slow
    hass.states.async_set("sun.sun", "above_horizon")
    local_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(local_entry.entry_id)
    await hass.async_block_till_done()
    assert local_entry.state is ConfigEntryState.LOADED
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == STATE_UNAVAILABLE
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == "off"


async def test_cached_roster_used_when_cloud_is_slow(
    hass: HomeAssistant, setup_local: MockConfigEntry, cloud: Any
) -> None:
    async def _hang() -> list[Any]:
        await asyncio.sleep(3600)
        return []

    cloud["async_get_stations"].side_effect = _hang
    with patch("custom_components.rockcore.ROSTER_CACHED_TIMEOUT", 0.05):
        assert await hass.config_entries.async_reload(setup_local.entry_id)
        await hass.async_block_till_done()
    assert setup_local.state is ConfigEntryState.LOADED


async def test_alarms_log_in_when_area_is_missing(hass: HomeAssistant) -> None:
    client = RockcoreClient(AsyncMock(), "a@b.c", "x")

    async def _login() -> None:
        client._area_id = "122"  # noqa: SLF001

    with (
        patch.object(client, "async_login", AsyncMock(side_effect=_login)) as login,
        patch.object(client, "_async_request", AsyncMock(return_value={"content": []})),
    ):
        assert await client.async_get_active_alarms() == []
    login.assert_awaited_once()

    client = RockcoreClient(AsyncMock(), "a@b.c", "x")
    with (
        patch.object(client, "async_login", AsyncMock()),
        pytest.raises(RockcoreError),
    ):
        await client.async_get_active_alarms()


def test_chatty_attributes_are_not_recorded() -> None:
    assert {"messages", "last_kind"} <= RockcoreLocalInverterSensor._unrecorded_attributes  # noqa: SLF001
    assert "proxy_status" in RockcoreLocalStationSensor._unrecorded_attributes  # noqa: SLF001
