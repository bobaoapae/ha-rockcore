"""The local (MQTT) source end to end, with the cloud and the broker mocked."""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.rockcore.const import DOMAIN

from .conftest import STATION_ID, setup as _setup  # noqa: F401

ORG = "71247"
TOPIC = "jowoiot/toServer/v2/062025121208"


def _doc(items: dict[str, Any], t: int = 1795988803291) -> bytes:
    return json.dumps(
        {"meta": {"expire": 90, "t": t}, "data": [{"k": k, "v": v} for k, v in items.items()]}
    ).encode()


LIVE = {
    "pa1": 29, "pa2": 74, "pb1": 22, "pb2": 74, "pc1": 17, "pc2": 73, "pd1": 17, "pd2": 73,
    "p1": 221, "p2": 6001, "p3": 0, "p4": 53, "p7": 94, "p8": 0,
}  # fmt: skip


def energy_doc(
    p6: int, inputs: tuple[int, int, int, int] = (191784, 235612, 157036, 225156)
) -> bytes:
    return _doc(
        {"p5": 88, "p6": p6, "pa3": inputs[0], "pb3": inputs[1], "pc3": inputs[2], "pd3": inputs[3]}
    )


def entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert found, unique_id
    return found


def state(hass: HomeAssistant, unique_id: str, platform: str = "sensor") -> Any:
    return hass.states.get(entity_id(hass, platform, unique_id))


async def test_values_from_mqtt(hass: HomeAssistant, setup_local: MockConfigEntry) -> None:
    # Before any message: power reads 0 (no message ever recorded), other
    # readings are unavailable and the energy is anchored on the cloud.
    assert float(state(hass, f"{ORG}_pv1_power").state) == 0
    assert state(hass, f"{ORG}_pv1_voltage").state == STATE_UNAVAILABLE
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.21)
    assert float(state(hass, f"{ORG}_energy_today").state) == pytest.approx(10.214)
    assert float(state(hass, f"{STATION_ID}_energy_total").state) == pytest.approx(1756.451)

    # Real payload shape, with UART chatter after the document.
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE) + b"HF42B6AT+SEND=68\r")
    await hass.async_block_till_done()

    pv1 = state(hass, f"{ORG}_pv1_power")
    assert float(pv1.state) == 29
    assert pv1.attributes["source"] == "local"
    assert float(state(hass, f"{ORG}_pv1_voltage").state) == 37.0
    assert float(state(hass, f"{ORG}_pv1_current").state) == pytest.approx(29 / 37)
    assert float(state(hass, f"{ORG}_grid_frequency").state) == pytest.approx(60.01)
    assert float(state(hass, f"{ORG}_grid_voltage").state) == 221
    assert float(state(hass, f"{ORG}_temperature").state) == 53
    assert float(state(hass, f"{ORG}_wifi_strength").state) == 94
    assert float(state(hass, f"{ORG}_dc_power").state) == 85.0
    assert float(state(hass, f"{STATION_ID}_dc_power").state) == 85.0
    assert state(hass, f"{ORG}_online", "binary_sensor").state == "on"
    assert state(hass, f"{STATION_ID}_online", "binary_sensor").state == "on"
    assert state(hass, f"{ORG}_last_local_message").attributes["messages"] == 1
    # p5 has not arrived yet.
    assert state(hass, f"{ORG}_power").state == STATE_UNAVAILABLE

    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_power").state) == 88.0
    assert float(state(hass, f"{STATION_ID}_power").state) == 88.0
    assert float(state(hass, f"{STATION_ID}_efficiency").state) == pytest.approx(88 / 17500 * 100)
    assert float(state(hass, f"{ORG}_pv1_energy").state) == pytest.approx(191.784)

    # Alarm entities come from the cloud and keep the same ids.
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == "off"
    assert float(state(hass, f"{STATION_ID}_active_alarms").state) == 0


async def test_stale_values_go_unavailable(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()

    freezer.tick(timedelta(minutes=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, f"{ORG}_pv1_power").state == STATE_UNAVAILABLE
    assert state(hass, f"{ORG}_grid_voltage").state == STATE_UNAVAILABLE
    assert state(hass, f"{ORG}_online", "binary_sensor").state == "off"
    # The AC power tolerates 20 minutes, the energy is always available.
    assert float(state(hass, f"{ORG}_power").state) == 88.0
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.21)

    freezer.tick(timedelta(minutes=17))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, f"{ORG}_power").state == STATE_UNAVAILABLE
    assert state(hass, f"{STATION_ID}_power").state == STATE_UNAVAILABLE
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.21)


async def test_power_is_zero_after_sunset(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    await hass.async_block_till_done()
    hass.states.async_set("sun.sun", "below_horizon")
    freezer.tick(timedelta(minutes=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    for key in ("pv1_power", "dc_power", "power"):
        assert float(state(hass, f"{ORG}_{key}").state) == 0, key
    assert float(state(hass, f"{STATION_ID}_power").state) == 0
    assert float(state(hass, f"{STATION_ID}_efficiency").state) == 0
    # Non-power readings still go unavailable.
    assert state(hass, f"{ORG}_pv1_voltage").state == STATE_UNAVAILABLE
    assert state(hass, f"{ORG}_temperature").state == STATE_UNAVAILABLE


async def test_energy_survives_module_reboot(
    hass: HomeAssistant,
    setup_local: MockConfigEntry,
    cloud: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))  # anchor
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809688))  # +100 Wh
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)

    # The module reboots: p6 goes back, then resumes from the lower value.
    freezer.tick(timedelta(minutes=1))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809100, (191000, 235000, 157000, 225000)))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809130, (191010, 235000, 157000, 225000)))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.34)
    assert float(state(hass, f"{ORG}_energy_today").state) == pytest.approx(10.344)
    assert float(state(hass, f"{STATION_ID}_energy_total").state) == pytest.approx(1756.581)
    assert float(state(hass, f"{ORG}_pv1_energy").state) == pytest.approx(191.794)


async def test_cloud_anchor_refined_once(
    hass: HomeAssistant,
    setup_local: MockConfigEntry,
    cloud: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    data = dict(cloud["async_get_device_data"].side_effect(ORG))
    data["accEnergy"] = "824260"
    data["dayEnergy"] = 10264
    cloud["async_get_device_data"].side_effect = None
    cloud["async_get_device_data"].return_value = data
    cloud["async_get_device_data"].reset_mock()

    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.26)
    assert float(state(hass, f"{ORG}_energy_today").state) == pytest.approx(10.264)
    assert cloud["async_get_device_data"].await_count == 1

    # A later reading does not ask again.
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809688))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud["async_get_device_data"].await_count == 1
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.36)
    # The plant took the cloud's day as well (22603 Wh in the mock + 100 Wh since).
    assert float(state(hass, f"{STATION_ID}_energy_today").state) == pytest.approx(22.703)


async def test_firmware_from_boot_message(
    hass: HomeAssistant, setup_local: MockConfigEntry
) -> None:
    async_fire_mqtt_message(
        hass, TOPIC, _doc({"g1": "2", "g2": "870", "g7": "2500"}, t=18000)
    )
    await hass.async_block_till_done()
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, f"device_{ORG}")})
    assert device is not None
    assert device.sw_version == "870"


async def test_energy_kept_across_reload(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809688))
    await hass.async_block_till_done()

    assert await hass.config_entries.async_reload(setup_local.entry_id)
    await hass.async_block_till_done()
    # Not re-anchored on the cloud: the stored accumulator wins.
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.31)
    freezer.tick(timedelta(minutes=10))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809738))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_energy_total").state) == pytest.approx(824.36)


async def test_readings_survive_reload(
    hass: HomeAssistant, setup_local: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    # p5 arrives only every ~10 min: a reload or restart must not blank the AC
    # power (and the plant sum) until the next one.
    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    async_fire_mqtt_message(hass, TOPIC, energy_doc(809588))
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))

    assert await hass.config_entries.async_reload(setup_local.entry_id)
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_power").state) == 88
    assert float(state(hass, f"{STATION_ID}_power").state) == 88
    assert float(state(hass, f"{ORG}_pv1_power").state) == 29

    # Restored readings keep their real age: past their max age they go stale.
    freezer.tick(timedelta(minutes=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, f"{ORG}_pv1_voltage").state == STATE_UNAVAILABLE
    assert float(state(hass, f"{ORG}_power").state) == 88
    freezer.tick(timedelta(minutes=20))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, f"{ORG}_power").state != "88.0"


async def test_starts_from_cache_without_cloud(
    hass: HomeAssistant, setup_local: MockConfigEntry, cloud: Any
) -> None:
    from custom_components.rockcore.api import RockcoreConnectionError  # noqa: PLC0415

    cloud["async_get_stations"].side_effect = RockcoreConnectionError("down")
    cloud["async_get_active_alarms"].side_effect = RockcoreConnectionError("down")
    assert await hass.config_entries.async_reload(setup_local.entry_id)
    await hass.async_block_till_done()
    assert setup_local.state is ConfigEntryState.LOADED

    async_fire_mqtt_message(hass, TOPIC, _doc(LIVE))
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_pv1_power").state) == 29
    # Only the alarm entities are unavailable.
    assert state(hass, f"{ORG}_alarm", "binary_sensor").state == STATE_UNAVAILABLE
    assert state(hass, f"{STATION_ID}_active_alarms").state == STATE_UNAVAILABLE


async def test_no_cloud_and_no_cache_retries(
    hass: HomeAssistant, mqtt_mock: Any, cloud: Any, local_entry: MockConfigEntry
) -> None:
    from custom_components.rockcore.api import RockcoreConnectionError  # noqa: PLC0415

    cloud["async_get_stations"].side_effect = RockcoreConnectionError("down")
    local_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(local_entry.entry_id)
    await hass.async_block_till_done()
    assert local_entry.state is ConfigEntryState.SETUP_RETRY


async def test_without_mqtt_retries(
    hass: HomeAssistant, cloud: Any, local_entry: MockConfigEntry
) -> None:
    local_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(local_entry.entry_id)
    await hass.async_block_till_done()
    assert local_entry.state is ConfigEntryState.SETUP_RETRY


async def test_unknown_module_is_ignored(
    hass: HomeAssistant, setup_local: MockConfigEntry
) -> None:
    async_fire_mqtt_message(hass, "jowoiot/toServer/v2/069999999999", _doc(LIVE))
    async_fire_mqtt_message(hass, TOPIC, b"HF42B6AT+SEND=306\r")
    await hass.async_block_till_done()
    assert float(state(hass, f"{ORG}_pv1_power").state) == 0  # nothing ever received
    assert state(hass, f"{ORG}_pv1_voltage").state == STATE_UNAVAILABLE
