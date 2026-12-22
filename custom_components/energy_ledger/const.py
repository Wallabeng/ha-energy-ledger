"""Constants for the Energy Ledger integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "energy_ledger"

CONF_LEDGER_FILE: Final = "ledger_file"
CONF_PRODUCTION: Final = "production_entity"
CONF_GRID_IMPORT: Final = "grid_import_entity"
CONF_GRID_EXPORT: Final = "grid_export_entity"

DEFAULT_LEDGER_FILE: Final = "energy_ledger.yaml"

# Number of past months offered in the entry form month selector.
FORM_MONTHS: Final = 36
# Appended to months with missing entries in the month selector.
MISSING_MARKER: Final = " ⚠️"

SERVICE_SET_MONTH: Final = "set_month"
SERVICE_DELETE_MONTH: Final = "delete_month"
SERVICE_ADD_INVESTMENT: Final = "add_investment"
SERVICE_REMOVE_INVESTMENT: Final = "remove_investment"
SERVICE_RELOAD: Final = "reload"
SERVICE_EXPORT: Final = "export_calculation"

ATTR_FILE_NAME: Final = "file_name"
ATTR_INCLUDE_ROWS: Final = "include_rows"
DEFAULT_EXPORT_FILE: Final = "energy_ledger_export.csv"

ATTR_MONTH: Final = "month"
ATTR_NOTE: Final = "note"
ATTR_DATE: Final = "date"
ATTR_LABEL: Final = "label"
ATTR_AMOUNT: Final = "amount"
ATTR_VALID_FROM: Final = "valid_from"

# Form fields: (section, key) -> unit. Order is the display order.
# The per-bill fixed-part overrides are deliberately not part of the form (set_month / file only).
FORM_FIELDS: Final[tuple[tuple[str, str, str], ...]] = (
    ("bill", "grid_eur", "EUR"),
    ("bill", "supplier_eur", "EUR"),
    ("bill", "supplier_kwh", "kWh"),
    ("bill", "community_eur", "EUR"),
    ("bill", "community_kwh", "kWh"),
    ("feed_in", "oemag_eur", "EUR"),
    ("feed_in", "oemag_kwh", "kWh"),
    ("feed_in", "community_eur", "EUR"),
    ("feed_in", "community_kwh", "kWh"),
)

# External statistics published to the recorder (monthly rows).
STAT_BENEFIT: Final = "benefit"
STAT_BILL: Final = "bill"
STAT_FEED_IN: Final = "feed_in"
STAT_NET_COST: Final = "net_cost"
STAT_SELF_CONSUMPTION: Final = "self_consumption"
STAT_PRICE: Final = "price"
