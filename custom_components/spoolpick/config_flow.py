"""Ask for the spoolpick server's address and check it answers."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SpoolpickApi
from .const import CONF_URL, DOMAIN


class SpoolpickConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip().rstrip("/")
            try:
                data = await SpoolpickApi(async_get_clientsession(self.hass), url).get("/api/summary")
                printer = data.get("printer") or "Spoolpick"
            except (HomeAssistantError, AttributeError):
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"Spoolpick ({printer})", data={CONF_URL: url})
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema(
            {vol.Required(CONF_URL, default="http://"): str}))
