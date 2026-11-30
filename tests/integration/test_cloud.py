"""The cloud source keeps working as before 1.3.0."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.rockcore.const import CONF_SOURCE, DOMAIN

from .conftest import INVERTERS, STATION_ID, make_entry

STATION_SENSOR_KEYS = {
    "power", "energy_today", "energy_month", "energy_year", "energy_total", "capacity",
    "efficiency", "co2_avoided", "last_update", "active_alarms", "isolated_alarm_inverters",
    "latest_alarm",
}  # fmt: skip
INVERTER_SENSOR_KEYS = {
    "power", "energy_today", "energy_month", "energy_year", "energy_total", "grid_voltage",
    "grid_frequency", "temperature", "wifi_strength", "last_update",
    *(f"pv{i}_{f}" for i in range(1, 5) for f in ("power", "voltage", "current")),
}  # fmt: skip
LOCAL_ONLY = {"dc_power", "last_local_message", *(f"pv{i}_energy" for i in range(1, 5))}


def _unique_ids(hass: HomeAssistant, entry_id: str, platform: str) -> set[str]:
    return {
        e.unique_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if e.domain == platform
    }


def _expected_sensors() -> set[str]:
    ids = {f"{STATION_ID}_{key}" for key in STATION_SENSOR_KEYS}
    for org_id in INVERTERS:
        ids |= {f"{org_id}_{key}" for key in INVERTER_SENSOR_KEYS}
    return ids


def _expected_binary() -> set[str]:
    ids = {f"{STATION_ID}_online", f"{STATION_ID}_alarm"}
    for org_id in INVERTERS:
        ids |= {f"{org_id}_online", f"{org_id}_alarm"}
    return ids


async def test_entry_without_option_stays_on_cloud(hass: HomeAssistant, cloud: Any) -> None:
    entry = make_entry(None)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    assert _unique_ids(hass, entry.entry_id, "sensor") == _expected_sensors()
    assert _unique_ids(hass, entry.entry_id, "binary_sensor") == _expected_binary()

    registry = er.async_get(hass)
    power = hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, "71247_power"))
    assert power.state == "54.0"
    assert power.attributes["source"] == "cloud"
    total = hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, "71247_energy_total"))
    assert float(total.state) == 824.21
    pv = hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, "71247_pv1_current"))
    assert pv.state == "0.85"
    online = hass.states.get(
        registry.async_get_entity_id("binary_sensor", DOMAIN, f"{STATION_ID}_online")
    )
    assert online.state == "on"
    assert online.attributes["source"] == "cloud"
    # No MQTT needed, no subscription made.
    assert "mqtt" not in hass.config.components


async def test_local_mode_keeps_the_same_unique_ids(
    hass: HomeAssistant, mqtt_mock: Any, cloud: Any
) -> None:
    hass.states.async_set("sun.sun", "above_horizon")
    entry = make_entry({CONF_SOURCE: "local"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    sensors = _unique_ids(hass, entry.entry_id, "sensor")
    assert _expected_sensors() <= sensors
    extra = {f"{STATION_ID}_dc_power"} | {
        f"{org_id}_{key}" for org_id in INVERTERS for key in LOCAL_ONLY
    }
    assert sensors - _expected_sensors() == extra
    assert _unique_ids(hass, entry.entry_id, "binary_sensor") == _expected_binary()


async def test_switching_source_reloads(hass: HomeAssistant, mqtt_mock: Any, cloud: Any) -> None:
    entry = make_entry(None)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.source == "cloud"

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["data_schema"]({"scan_interval": 60})["source"] == "cloud"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"source": "local", "scan_interval": 60}
    )
    await hass.async_block_till_done()
    assert entry.options == {"source": "local", "scan_interval": 60}
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.source == "local"
