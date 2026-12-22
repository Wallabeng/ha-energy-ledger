"""Input fields of the 'enter bill' form."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import EnergyLedgerConfigEntry, EnergyLedgerData
from .const import DOMAIN, FORM_FIELDS
from .entity import EnergyLedgerEntity
from .ledger import FIXED_PARTS


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyLedgerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the form fields."""
    # Remove the fixed-part fields earlier versions had in the form.
    registry = er.async_get(hass)
    for part in FIXED_PARTS:
        unique_id = f"{entry.entry_id}_form_bill_{part}_fixed_eur"
        if entity_id := registry.async_get_entity_id("number", DOMAIN, unique_id):
            registry.async_remove(entity_id)

    async_add_entities(
        FormNumber(entry.runtime_data, entry.entry_id, section, key, unit)
        for section, key, unit in FORM_FIELDS
    )


class FormNumber(EnergyLedgerEntity, NumberEntity):
    """One field of the form (not persisted until 'save' is pressed)."""

    _attr_should_poll = False
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = 1_000_000

    def __init__(self, data: EnergyLedgerData, entry_id: str, section: str, key: str, unit: str) -> None:
        """Initialise the field."""
        super().__init__(entry_id, f"form_{section}_{key}")
        self._data = data
        self._field = (section, key)
        self._attr_native_unit_of_measurement = unit
        self._attr_native_step = 0.001 if unit == "kWh" else 0.01

    async def async_added_to_hass(self) -> None:
        """Subscribe to form changes."""
        self.async_on_remove(self._data.form.add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> float | None:
        """Return the current form value."""
        return self._data.form.values.get(self._field)

    async def async_set_native_value(self, value: float) -> None:
        """Update the form value."""
        self._data.form.values[self._field] = value
        self.async_write_ha_state()
