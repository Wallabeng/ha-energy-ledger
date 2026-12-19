"""Month selector of the 'enter bill' form."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import EnergyLedgerConfigEntry, EnergyLedgerData
from .const import FORM_MONTHS
from .entity import EnergyLedgerEntity
from .ledger import add_months, month_key


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyLedgerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the month selector."""
    async_add_entities([FormMonthSelect(entry.runtime_data, entry.entry_id)])


class FormMonthSelect(EnergyLedgerEntity, SelectEntity):
    """Selects the month the form edits; loads its stored values."""

    _attr_should_poll = False

    def __init__(self, data: EnergyLedgerData, entry_id: str) -> None:
        """Initialise the select."""
        super().__init__(entry_id, "form_month")
        self._data = data

    async def async_added_to_hass(self) -> None:
        """Subscribe to form changes."""
        self.async_on_remove(self._data.form.add_listener(self.async_write_ha_state))

    @property
    def options(self) -> list[str]:
        """Return the selectable months, newest first."""
        first = dt_util.now().date().replace(day=1)
        months = [month_key(add_months(first, -i)) for i in range(FORM_MONTHS)]
        # always keep existing ledger months selectable
        months += [m for m in self._data.coordinator.ledger.months if m not in months]
        return sorted(set(months), reverse=True)

    @property
    def current_option(self) -> str | None:
        """Return the month currently loaded in the form."""
        return self._data.form.month or None

    async def async_select_option(self, option: str) -> None:
        """Load the chosen month into the form."""
        self._data.form.load(self._data.coordinator.ledger, option)
