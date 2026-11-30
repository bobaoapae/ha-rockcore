"""The config flow stores the data source in the options."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.rockcore.const import DOMAIN


async def test_user_flow_defaults_to_local(hass: HomeAssistant, cloud: Any) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    defaults = result["data_schema"]({"email": "a@b.c", "password": "x"})
    assert defaults["source"] == "local"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "a@b.c", "password": "x", "source": "cloud"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"email": "a@b.c", "password": "x"}
    assert result["options"] == {"source": "cloud"}
