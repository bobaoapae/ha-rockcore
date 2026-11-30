"""Shared JSON stores, one file for every config entry of the integration."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORE_SAVE_DELAY, STORE_VERSION


class SharedStore:
    """A ``Store`` holding one dict per config entry id."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        """Initialise; call :meth:`async_load` before use."""
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, key)
        self._content: dict[str, Any] | None = None

    async def async_load(self) -> None:
        """Read the file once."""
        if self._content is None:
            self._content = await self._store.async_load() or {}

    def get(self, entry_id: str) -> Any:
        """Stored value of an entry, or None."""
        return (self._content or {}).get(entry_id)

    def set(self, entry_id: str, value: Any) -> None:
        """Replace an entry's value and schedule a save."""
        if self._content is None:
            self._content = {}
        self._content[entry_id] = value
        self._store.async_delay_save(lambda: self._content or {}, STORE_SAVE_DELAY)

    async def async_save_now(self) -> None:
        """Write immediately (unload)."""
        if self._content is not None:
            await self._store.async_save(self._content)


def shared_store(hass: HomeAssistant, key: str) -> SharedStore:
    """Return the integration-wide store for ``key``."""
    stores: dict[str, SharedStore] = hass.data.setdefault(DOMAIN, {}).setdefault("stores", {})
    if key not in stores:
        stores[key] = SharedStore(hass, key)
    return stores[key]
