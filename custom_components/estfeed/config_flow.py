"""Config flow for the Estfeed integration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .api import EstfeedAuthError, EstfeedClient, EstfeedError
from .const import (
    CONF_BACKFILL_MONTHS,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_FRIENDLY_NAME,
    CONF_MARGIN_EUR_PER_KWH,
    CONF_PRODUCTION_MARGIN_EUR_PER_KWH,
    CONF_PRODUCTION_VAT_PERCENT,
    CONF_RESOLUTION,
    CONF_VAT_PERCENT,
    DEFAULT_BACKFILL_MONTHS,
    DEFAULT_FRIENDLY_NAME,
    DEFAULT_MARGIN_EUR_PER_KWH,
    DEFAULT_PRODUCTION_MARGIN_EUR_PER_KWH,
    DEFAULT_PRODUCTION_VAT_PERCENT,
    DEFAULT_VAT_PERCENT,
    DOMAIN,
    MAX_BACKFILL_MONTHS,
    MIN_BACKFILL_MONTHS,
    Resolution,
)
from .utils import slugify

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CLIENT_ID): str,
        vol.Required(CONF_CLIENT_SECRET): _PASSWORD_SELECTOR,
        vol.Required(CONF_FRIENDLY_NAME, default=DEFAULT_FRIENDLY_NAME): str,
    }
)


class EstfeedConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Estfeed."""

    VERSION = 1

    def _slug_in_use(self, slug: str) -> bool:
        """True if another entry's friendly name slugifies to ``slug``.

        Entity unique_ids and statistic_ids are derived from the slug, so a
        collision would silently merge two entries' entities/statistics.
        Config-flow uniqueness is per client_id, so names must be checked
        separately across ALL entries of the domain (not just those sharing
        this flow's unique_id).
        """
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if slugify(entry.data.get(CONF_FRIENDLY_NAME, entry.title)) == slug:
                return True
        return False

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step where the user enters API credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._validate(user_input)
            except EstfeedAuthError:
                errors["base"] = "invalid_auth"
            except EstfeedError:
                errors["base"] = "cannot_connect"
            else:
                # unique_id (client_id) abort must run before the slug check
                # so re-adding an existing key aborts instead of tripping
                # over its own friendly name.
                await self.async_set_unique_id(user_input[CONF_CLIENT_ID])
                self._abort_if_unique_id_configured()
                if self._slug_in_use(slugify(user_input[CONF_FRIENDLY_NAME])):
                    errors["base"] = "slug_in_use"
                else:
                    return self.async_create_entry(
                        title=user_input[CONF_FRIENDLY_NAME], data=user_input
                    )

        return self.async_show_form(step_id="user", data_schema=_USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:  # noqa: ARG002
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            full = {**entry.data, **user_input}
            try:
                await self._validate(full)
            except EstfeedAuthError:
                errors["base"] = "invalid_auth"
            except EstfeedError:
                errors["base"] = "cannot_connect"
            else:
                new_client_id = full[CONF_CLIENT_ID]
                if new_client_id != entry.unique_id:
                    for other in self.hass.config_entries.async_entries(DOMAIN):
                        if other.entry_id != entry.entry_id and other.unique_id == new_client_id:
                            return self.async_abort(reason="already_configured")
                    self.hass.config_entries.async_update_entry(entry, unique_id=new_client_id)
                return self.async_update_reload_and_abort(
                    entry, data=full, reason="reauth_successful"
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_CLIENT_ID, default=entry.data.get(CONF_CLIENT_ID, "")): str,
                vol.Required(CONF_CLIENT_SECRET): _PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(step_id="reauth_confirm", data_schema=schema, errors=errors)

    async def _validate(self, user_input: dict[str, Any]) -> None:
        session = async_get_clientsession(self.hass)
        client = EstfeedClient(
            session=session,
            client_id=user_input[CONF_CLIENT_ID],
            client_secret=user_input[CONF_CLIENT_SECRET],
        )
        end = datetime.now(tz=UTC)
        start = end - timedelta(days=7)
        await client.list_metering_points(start, end)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:  # noqa: ARG004
        return EstfeedOptionsFlow()


class EstfeedOptionsFlow(OptionsFlow):
    """Handle Estfeed integration options.

    HA assigns ``self.config_entry`` automatically when instantiating the flow;
    in modern versions it's a read-only property, so don't override __init__.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options
        current_res = current.get(CONF_RESOLUTION, Resolution.HOUR.value)
        if current_res == "fifteen_min":
            current_res = Resolution.QUARTER_HOUR.value
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_RESOLUTION,
                    default=current_res,
                ): vol.In([Resolution.HOUR.value, Resolution.QUARTER_HOUR.value]),
                vol.Required(
                    CONF_BACKFILL_MONTHS,
                    default=current.get(CONF_BACKFILL_MONTHS, DEFAULT_BACKFILL_MONTHS),
                ): vol.All(int, vol.Range(min=MIN_BACKFILL_MONTHS, max=MAX_BACKFILL_MONTHS)),
                vol.Required(
                    CONF_VAT_PERCENT,
                    default=current.get(CONF_VAT_PERCENT, DEFAULT_VAT_PERCENT),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=100.0)),
                vol.Required(
                    CONF_MARGIN_EUR_PER_KWH,
                    default=current.get(CONF_MARGIN_EUR_PER_KWH, DEFAULT_MARGIN_EUR_PER_KWH),
                ): vol.All(vol.Coerce(float), vol.Range(min=-1.0, max=1.0)),
                vol.Required(
                    CONF_PRODUCTION_VAT_PERCENT,
                    default=current.get(
                        CONF_PRODUCTION_VAT_PERCENT, DEFAULT_PRODUCTION_VAT_PERCENT
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=100.0)),
                vol.Required(
                    CONF_PRODUCTION_MARGIN_EUR_PER_KWH,
                    default=current.get(
                        CONF_PRODUCTION_MARGIN_EUR_PER_KWH,
                        DEFAULT_PRODUCTION_MARGIN_EUR_PER_KWH,
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=-1.0, max=1.0)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
