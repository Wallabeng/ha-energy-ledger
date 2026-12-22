"""Save button of the 'enter bill' form."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import EnergyLedgerConfigEntry, EnergyLedgerData, _apply
from .const import DEFAULT_EXPORT_FILE
from .entity import EnergyLedgerEntity
from .ledger import Ledger, MonthEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyLedgerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons."""
    async_add_entities(
        [
            FormSaveButton(entry.runtime_data, entry.entry_id),
            ExportButton(entry.runtime_data, entry.entry_id),
        ]
    )


class FormSaveButton(EnergyLedgerEntity, ButtonEntity):
    """Writes the form's bill and feed-in values for the selected month."""

    def __init__(self, data: EnergyLedgerData, entry_id: str) -> None:
        """Initialise the button."""
        super().__init__(entry_id, "form_save")
        self._data = data

    async def async_press(self) -> None:
        """Persist the form."""
        form = self._data.form
        month = form.month
        values = dict(form.values)

        def mutate(ledger: Ledger) -> None:
            entry = ledger.months.setdefault(month, MonthEntry())
            # The form owns its fields; energy, note and fixed-part overrides are kept
            # (the overrides only as long as there is a bill they belong to).
            bill = {k: v for (s, k), v in values.items() if s == "bill" and v is not None}
            overrides = {k: v for k, v in entry.bill.items() if ("bill", k) not in values}
            entry.bill = {**bill, **overrides} if bill else {}
            entry.feed_in = {k: v for (s, k), v in values.items() if s == "feed_in" and v is not None}
            if entry.is_empty():
                ledger.months.pop(month, None)

        await _apply(self.hass, mutate)


class ExportButton(EnergyLedgerEntity, ButtonEntity):
    """Writes the detailed calculation to energy_ledger_export.csv."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, data: EnergyLedgerData, entry_id: str) -> None:
        """Initialise the button."""
        super().__init__(entry_id, "export")
        self._data = data

    async def async_press(self) -> None:
        """Export."""
        await self._data.coordinator.async_export(DEFAULT_EXPORT_FILE)
