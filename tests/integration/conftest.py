"""Fixtures: a mocked Rockcore cloud with one plant of two inverters."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rockcore.const import CONF_SOURCE, DOMAIN

STATION_ID = "56708"
INVERTERS = {
    "71247": {"sn": "012025121208", "mdm": "dev_b0700214", "acc": 824210, "day": 10214},
    "71248": {"sn": "012025120809", "mdm": "dev_d0e989df", "acc": 932241, "day": 12389},
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Load the integration from custom_components/."""


@pytest.fixture(autouse=True)
async def sao_paulo(hass: HomeAssistant) -> None:
    """Run in the reference plant's timezone."""
    await hass.config.async_set_time_zone("America/Sao_Paulo")


def _station() -> dict[str, Any]:
    return {
        "id": STATION_ID,
        "name": "Joao assis",
        "power": 159,
        "dayEnergy": 22603,
        "monthEnergy": "479547",
        "yearEnergy": "1756451",
        "accEnergy": "1756451",
        "installCapacity": 17.5,
        "saveCarbonNum": 1.751,
        "efficiency": 1,
        "state": True,
        "lastUpdateTime": "1795987430766",
    }


def _rows() -> list[dict[str, Any]]:
    return [
        {"orgId": org_id, "sn": inv["sn"], "name": inv["sn"], "devMdmId": inv["mdm"], "power": 50}
        for org_id, inv in INVERTERS.items()
    ]


def _device_data(org_id: str) -> dict[str, Any]:
    inv = INVERTERS[org_id]
    return {
        "orgId": org_id,
        "devMdmId": inv["mdm"],
        "power": 54,
        "dayEnergy": inv["day"],
        "monthEnergy": "216578",
        "yearEnergy": str(inv["acc"]),
        "accEnergy": str(inv["acc"]),
        "powerType": "2500",
        "otaVersion": "869",
        "model": "RC8021",
    }


def _device_detail(org_id: str) -> dict[str, Any]:
    return {
        "orgId": org_id,
        "sn": INVERTERS[org_id]["sn"],
        "volt": 221,
        "temperature": 53,
        "frequency": 59.96,
        "wifiStrength": 94,
        "isOnline": True,
        "lastUpdateTime": "1795987399300",
        "pvList": [{"volt": 33, "current": 0.85, "power": 28}] * 4,
    }


@pytest.fixture
def cloud() -> Generator[dict[str, AsyncMock]]:
    """Patch every cloud call the integration makes."""
    target = "custom_components.rockcore.api.RockcoreClient"
    mocks = {
        "async_login": AsyncMock(return_value=None),
        "async_get_stations": AsyncMock(return_value=[_station()]),
        "async_get_station": AsyncMock(return_value=_station()),
        "async_get_station_info": AsyncMock(return_value={}),
        "async_get_station_devices": AsyncMock(return_value=_rows()),
        "async_get_device_data": AsyncMock(side_effect=_device_data),
        "async_get_device_detail": AsyncMock(side_effect=_device_detail),
        "async_get_active_alarms": AsyncMock(return_value=[]),
        "async_get_latest_alarm": AsyncMock(return_value=None),
        "async_get_recent_alarms": AsyncMock(return_value=[]),
    }
    patchers = [patch(f"{target}.{name}", mock) for name, mock in mocks.items()]
    for patcher in patchers:
        patcher.start()
    yield mocks
    for patcher in patchers:
        patcher.stop()


def make_entry(options: dict[str, Any] | None) -> MockConfigEntry:
    """A config entry; ``options=None`` is an entry from before 1.3.0."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="bobaoapae",
        unique_id="usr_1",
        data={CONF_EMAIL: "user@example.com", CONF_PASSWORD: "secret"},
        options=options or {},
        version=1,
    )


@pytest.fixture
def local_entry() -> MockConfigEntry:
    """An entry on the local source."""
    return make_entry({CONF_SOURCE: "local"})


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.states.async_set("sun.sun", "above_horizon")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
async def setup_local(
    hass: HomeAssistant, mqtt_mock: Any, cloud: Any, local_entry: MockConfigEntry
) -> MockConfigEntry:
    await setup(hass, local_entry)
    assert local_entry.state is ConfigEntryState.LOADED
    return local_entry
