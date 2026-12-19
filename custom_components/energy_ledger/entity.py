"""Base entity for Energy Ledger."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN


class EnergyLedgerEntity(Entity):
    """Common attributes of all Energy Ledger entities."""

    _attr_has_entity_name = True

    def __init__(self, entry_id: str, key: str) -> None:
        """Initialise the entity."""
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
            name="Energy Ledger",
            entry_type=DeviceEntryType.SERVICE,
        )
