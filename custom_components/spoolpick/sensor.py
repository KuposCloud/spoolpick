"""Spoolpick sensors: one status sensor (for the card) and one per tray (for automations)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coord = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [SpoolpickStatus(coord, entry)]
    entities += [SpoolpickTray(coord, entry, t["id"], t["label"]) for t in coord.data.get("trays", [])]
    add(entities)


class _Base(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coord, entry: ConfigEntry) -> None:
        super().__init__(coord)
        self._entry = entry
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Spoolpick",
                                            manufacturer="Spoolpick", configuration_url=coord.api.url)


class SpoolpickStatus(_Base):
    """State = how many things need you. Attributes carry everything the card draws."""
    _attr_name = "Status"
    _attr_icon = "mdi:printer-3d-nozzle"
    _attr_native_unit_of_measurement = "to do"
    _unrecorded_attributes = frozenset({"trays", "checks", "actions", "low", "print", "needs", "page"})

    def __init__(self, coord, entry) -> None:
        super().__init__(coord, entry)
        self._attr_unique_id = f"{entry.entry_id}_status"

    @property
    def native_value(self) -> int:
        return self.coordinator.data.get("needs_you", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        return {k: d.get(k) for k in ("printer", "dry_run", "trays", "needs", "checks", "low", "print", "actions", "page")}


class SpoolpickTray(_Base):
    """State = grams left on the spool in this tray (empty: unknown)."""
    _attr_icon = "mdi:printer-3d-nozzle-outline"
    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coord, entry, tray_id: str, label: str) -> None:
        super().__init__(coord, entry)
        self._tray = tray_id
        self._attr_name = label
        self._attr_unique_id = f"{entry.entry_id}_{tray_id.split('.')[-1]}"

    def _t(self) -> dict[str, Any]:
        return next((t for t in self.coordinator.data.get("trays", []) if t["id"] == self._tray), {})

    @property
    def native_value(self):
        cur = self._t().get("current")
        return cur.get("remaining") if cur else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        t = self._t()
        cur = t.get("current") or {}
        return {"tray": self._tray, "status": t.get("status"), "loaded": t.get("name"),
                "spool": cur.get("name"), "vendor": cur.get("vendor"), "material": cur.get("material"),
                "colour": cur.get("colour") or t.get("colour"), "initial": cur.get("initial"),
                "percent": round(100 * cur["remaining"] / cur["initial"]) if cur.get("initial") else None,
                "estimate": cur.get("estimate"), "spool_id": cur.get("id")}
