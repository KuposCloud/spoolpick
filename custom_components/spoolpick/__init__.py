"""Spoolpick: spool tracking for Bambu printers, on top of Spoolman.

The spoolpick server (running next to Spoolman) does the matching and the Spoolman
writes. This integration shows its status in Home Assistant and lets dashboards,
automations and the Spoolpick card act on it, so everything works through HA's own
login, at home or away.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import CoreState, Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SpoolpickApi
from .const import CARD_URL, CONF_URL, DOMAIN, SCAN_INTERVAL, VERSION

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR]


class SpoolpickCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, api: SpoolpickApi) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=SCAN_INTERVAL)
        self.api = api

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.api.get("/api/summary")
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    _register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    api = SpoolpickApi(async_get_clientsession(hass), entry.data[CONF_URL])
    coordinator = SpoolpickCoordinator(hass, api)
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    if not hass.data[DOMAIN].get("_card"):
        await hass.http.async_register_static_paths([StaticPathConfig(
            CARD_URL, str(Path(__file__).parent / "frontend" / "spoolpick-card.js"), False)])
        add_extra_js_url(hass, f"{CARD_URL}?v={VERSION}")
        hass.data[DOMAIN]["_card"] = True
        if hass.state is CoreState.running:
            await _register_card_resource(hass)
        else:
            async def _later(_: Event) -> None:
                await _register_card_resource(hass)
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _later)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _register_card_resource(hass: HomeAssistant) -> None:
    """Add (or update) the card as a dashboard resource, so dashboards always load it,
    and the ?v= changes with each version so browsers fetch the new card."""
    try:
        lovelace = hass.data.get("lovelace")
        if lovelace is None:
            return
        # HA 2025.2+: LovelaceData.resource_mode; older: .mode / dict["mode"]
        mode = getattr(lovelace, "resource_mode", None) or getattr(lovelace, "mode", None)             or (lovelace.get("mode") if isinstance(lovelace, dict) else None)
        resources = getattr(lovelace, "resources", None) or (lovelace.get("resources") if isinstance(lovelace, dict) else None)
        if mode != "storage" or resources is None:
            _LOGGER.info("Dashboards aren't in storage mode; add %s as a dashboard resource yourself", CARD_URL)
            return            # YAML dashboards: add the resource yourself (the card also loads via extra JS)
        if not getattr(resources, "loaded", True):
            await resources.async_load()
            resources.loaded = True
        url = f"{CARD_URL}?v={VERSION}"
        for item in resources.async_items():
            if item.get("url", "").split("?")[0] == CARD_URL:
                if item["url"] != url:
                    await resources.async_update_item(item["id"], {"res_type": "module", "url": url})
                return
        await resources.async_create_item({"res_type": "module", "url": url})
    except Exception:  # noqa: BLE001 - never block setup over a dashboard resource
        _LOGGER.warning("Couldn't add the Spoolpick card as a dashboard resource; add %s yourself", CARD_URL, exc_info=True)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok


def _coordinator(hass: HomeAssistant) -> SpoolpickCoordinator:
    for key, value in hass.data.get(DOMAIN, {}).items():
        if not key.startswith("_"):
            return value
    raise HomeAssistantError("Spoolpick is not set up")


def _register_services(hass: HomeAssistant) -> None:
    """Each action forwards to the spoolpick server and returns its answer."""

    async def call(path: str, payload: dict[str, Any] | None = None, get: bool = False, **params: Any):
        coord = _coordinator(hass)
        data = await (coord.api.get(path, **params) if get else coord.api.post(path, payload or {}))
        if not get:
            await coord.async_request_refresh()
        return data

    async def candidates(c: ServiceCall) -> ServiceResponse:
        return await call("/api/candidates", get=True, slot=c.data["tray"])

    async def link(c: ServiceCall) -> ServiceResponse:
        return await call("/api/link", {"slot": c.data["tray"], "spool_id": c.data["spool_id"]})

    async def weigh(c: ServiceCall) -> ServiceResponse:
        d = c.data
        if "grams_left" in d:
            payload = {"spool_id": d["spool_id"], "net": d["grams_left"]}
        elif "scale_reading" in d:
            payload = {"spool_id": d["spool_id"], "gross": d["scale_reading"]}
        elif "use_estimate_tray" in d:
            payload = {"spool_id": d["spool_id"], "estimate_slot": d["use_estimate_tray"]}
        else:
            raise HomeAssistantError("Give grams_left, scale_reading or use_estimate_tray")
        return await call("/api/weigh", payload)

    async def archive(c: ServiceCall) -> ServiceResponse:
        payload = {"spool_id": c.data["spool_id"]}
        if "check_id" in c.data:
            payload["post"] = c.data["check_id"]
        return await call("/api/archive", payload)

    async def undo(c: ServiceCall) -> ServiceResponse:
        return await call("/api/undo", {"action": c.data["action_id"]})

    async def charge(c: ServiceCall) -> ServiceResponse:
        return await call("/api/charge", {"post": c.data["check_id"], "spool_id": c.data["spool_id"]})

    async def dismiss(c: ServiceCall) -> ServiceResponse:
        return await call("/api/dismiss", {"post": c.data["check_id"]})

    async def search(c: ServiceCall) -> ServiceResponse:
        res = await call("/api/db", get=True, slot=c.data.get("tray", ""), q=c.data.get("query", ""))
        return {"results": res}

    async def add_roll(c: ServiceCall) -> ServiceResponse:
        d = c.data
        payload: dict[str, Any] = {"slot": d.get("tray", "")}
        if "external_id" in d:
            payload["external_id"] = d["external_id"]
        else:
            payload["manual"] = {k: d.get(k, "") for k in ("name", "vendor", "material", "colour", "weight", "spool_weight")}
        return await call("/api/create", payload)

    async def refresh(c: ServiceCall) -> None:
        await _coordinator(hass).async_request_refresh()

    S = SupportsResponse
    services = {
        "candidates": (candidates, {vol.Required("tray"): cv.string}, S.ONLY),
        "link": (link, {vol.Required("tray"): cv.string, vol.Required("spool_id"): cv.positive_int}, S.OPTIONAL),
        "weigh": (weigh, {vol.Required("spool_id"): cv.positive_int,
                          vol.Optional("grams_left"): vol.Coerce(float),
                          vol.Optional("scale_reading"): vol.Coerce(float),
                          vol.Optional("use_estimate_tray"): cv.string}, S.OPTIONAL),
        "archive": (archive, {vol.Required("spool_id"): cv.positive_int,
                              vol.Optional("check_id"): cv.positive_int}, S.OPTIONAL),
        "undo": (undo, {vol.Required("action_id"): cv.positive_int}, S.OPTIONAL),
        "charge": (charge, {vol.Required("check_id"): cv.positive_int,
                            vol.Required("spool_id"): cv.positive_int}, S.OPTIONAL),
        "dismiss": (dismiss, {vol.Required("check_id"): cv.positive_int}, S.OPTIONAL),
        "search": (search, {vol.Optional("query", default=""): cv.string,
                            vol.Optional("tray", default=""): cv.string}, S.ONLY),
        "add_roll": (add_roll, {vol.Optional("tray", default=""): cv.string,
                                vol.Optional("external_id"): cv.string,
                                vol.Optional("name"): cv.string, vol.Optional("vendor"): cv.string,
                                vol.Optional("material"): cv.string, vol.Optional("colour"): cv.string,
                                vol.Optional("weight"): vol.Coerce(float),
                                vol.Optional("spool_weight"): vol.Coerce(float)}, S.OPTIONAL),
        "refresh": (refresh, {}, S.NONE),
    }
    for name, (handler, schema, resp) in services.items():
        hass.services.async_register(DOMAIN, name, handler, schema=vol.Schema(schema), supports_response=resp)
