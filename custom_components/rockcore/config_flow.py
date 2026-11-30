"""Config flow for the Rockcore Solar (RC-C) integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import RockcoreAuthError, RockcoreClient, RockcoreError
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_SOURCE,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SOURCE,
    LEGACY_SOURCE,
    SOURCE_CLOUD,
    SOURCE_LOCAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .coordinator import RockcoreConfigEntry

_LOGGER = logging.getLogger(__name__)

SOURCE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[SOURCE_LOCAL, SOURCE_CLOUD],
        translation_key=CONF_SOURCE,
        mode=SelectSelectorMode.LIST,
    )
)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
        vol.Required(CONF_SOURCE, default=DEFAULT_SOURCE): SOURCE_SELECTOR,
    }
)


class RockcoreConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Rockcore Solar config flow."""

    VERSION = 1

    async def _async_validate(self, email: str, password: str) -> tuple[RockcoreClient, str]:
        """Log in and return the client plus the account id."""
        client = RockcoreClient(async_get_clientsession(self.hass), email, password)
        await client.async_login()
        return client, client.user_id or email

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            try:
                client, account_id = await self._async_validate(email, password)
            except RockcoreAuthError as err:
                # The cloud locks the account after ten bad passwords, so the
                # remaining-attempts hint is worth showing verbatim.
                _LOGGER.debug("Rockcore rejected the credentials: %s", err)
                errors["base"] = "invalid_auth"
            except RockcoreError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(account_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=client.user_name or email,
                    data={CONF_EMAIL: email, CONF_PASSWORD: password},
                    options={CONF_SOURCE: user_input.get(CONF_SOURCE, DEFAULT_SOURCE)},
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication after the credentials stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()

        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            try:
                await self._async_validate(entry.data[CONF_EMAIL], password)
            except RockcoreAuthError:
                errors["base"] = "invalid_auth"
            except RockcoreError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD, autocomplete="current-password"
                        )
                    )
                }
            ),
            description_placeholders={CONF_EMAIL: entry.data[CONF_EMAIL]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: RockcoreConfigEntry) -> RockcoreOptionsFlow:
        """Return the options flow."""
        return RockcoreOptionsFlow()


class RockcoreOptionsFlow(OptionsFlow):
    """Handle the Rockcore Solar options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick the data source and the cloud polling interval."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SOURCE: user_input[CONF_SOURCE],
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                }
            )

        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, int(DEFAULT_SCAN_INTERVAL.total_seconds())
        )
        source = self.config_entry.options.get(CONF_SOURCE, LEGACY_SOURCE)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SOURCE, default=source): SOURCE_SELECTOR,
                    vol.Required(CONF_SCAN_INTERVAL, default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=10,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
        )
