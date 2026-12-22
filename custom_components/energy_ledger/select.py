"""Month selector of the 'enter bill' form."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import EnergyLedgerConfigEntry, EnergyLedgerData
from .const import FORM_MONTHS, MISSING_MARKER
from .entity import EnergyLedgerEntity
from .ledger import FIXED_PARTS, add_months, month_key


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
        # metered energy can change which months are incomplete
        self.async_on_remove(self._data.coordinator.async_add_listener(self.async_write_ha_state))

    @property
    def _missing(self) -> dict[str, list[str]]:
        """Return the missing entries of all incomplete months."""
        return {r.month: r.missing_fields for r in self._data.coordinator.data.months if r.missing_fields}

    @property
    def options(self) -> list[str]:
        """Return the selectable months, newest first; incomplete ones are marked."""
        first = dt_util.now().date().replace(day=1)
        months = [month_key(add_months(first, -i)) for i in range(FORM_MONTHS)]
        # always keep existing ledger months selectable
        months += [m for m in self._data.coordinator.ledger.months if m not in months]
        missing = self._missing
        return [m + MISSING_MARKER if m in missing else m for m in sorted(set(months), reverse=True)]

    @property
    def current_option(self) -> str | None:
        """Return the month currently loaded in the form."""
        month = self._data.form.month
        if not month:
            return None
        return month + MISSING_MARKER if month in self._missing else month

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the plain month, what is still missing and its fixed parts."""
        month, missing = self._data.form.month, self._missing
        return {
            "month": month,
            "missing_fields": missing.get(month, []),
            "incomplete_months": sorted(missing),
            # flat keys, so that dashboards can show them as attribute rows
            **{
                f"{part}_fixed_eur": self._data.coordinator.ledger.applied_fixed(part, month)[0]
                for part in FIXED_PARTS
                if month
            },
        }

    async def async_select_option(self, option: str) -> None:
        """Load the chosen month into the form."""
        self._data.form.load(self._data.coordinator.ledger, option.removesuffix(MISSING_MARKER))
