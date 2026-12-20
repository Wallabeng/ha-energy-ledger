"""Energy Ledger: monthly electricity bills, feed-in and PV payback in Home Assistant."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import PurePosixPath

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_AMOUNT,
    ATTR_DATE,
    ATTR_FILE_NAME,
    ATTR_INCLUDE_ROWS,
    ATTR_LABEL,
    ATTR_MONTH,
    ATTR_NOTE,
    ATTR_VALID_FROM,
    DEFAULT_EXPORT_FILE,
    DOMAIN,
    FORM_FIELDS,
    SERVICE_ADD_INVESTMENT,
    SERVICE_DELETE_MONTH,
    SERVICE_EXPORT,
    SERVICE_RELOAD,
    SERVICE_REMOVE_INVESTMENT,
    SERVICE_SET_MONTH,
)
from .coordinator import EnergyLedgerCoordinator
from .ledger import (
    ENERGY_FIELDS,
    FIXED_PARTS,
    Investment,
    Ledger,
    LedgerError,
    MonthEntry,
    month_key,
    parse_month,
)

PLATFORMS: list[Platform] = [Platform.BUTTON, Platform.NUMBER, Platform.SELECT, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class FormState:
    """Values of the 'enter bill' form shared by the select/number/button entities."""

    month: str = ""
    values: dict[tuple[str, str], float | None] = field(default_factory=dict)
    _listeners: list[Callable[[], None]] = field(default_factory=list)

    def load(self, ledger: Ledger, month: str) -> None:
        """Load the stored values of ``month`` into the form."""
        entry = ledger.months.get(month, MonthEntry())
        self.month = month
        self.values = {(section, key): getattr(entry, section).get(key) for section, key, _ in FORM_FIELDS}
        self.notify()

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener called whenever the form changes."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def notify(self) -> None:
        """Notify all listeners."""
        for listener in list(self._listeners):
            listener()


@dataclass
class EnergyLedgerData:
    """Runtime data of the config entry."""

    coordinator: EnergyLedgerCoordinator
    form: FormState


type EnergyLedgerConfigEntry = ConfigEntry[EnergyLedgerData]


def _month(value: object) -> str:
    try:
        return month_key(parse_month(str(value)))
    except LedgerError as err:
        raise vol.Invalid(str(err)) from err


_AMOUNT = vol.All(vol.Coerce(float), vol.Range(min=0))

SET_MONTH_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MONTH): _month,
        **{
            vol.Optional(key if section == "bill" else f"feed_in_{key}"): _AMOUNT
            for section, key, _ in FORM_FIELDS
        },
        **{vol.Optional(key): _AMOUNT for key in ENERGY_FIELDS},
        vol.Optional(ATTR_NOTE): cv.string,
    }
)
DELETE_MONTH_SCHEMA = vol.Schema({vol.Required(ATTR_MONTH): _month})
ADD_INVESTMENT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DATE): cv.date,
        vol.Required(ATTR_LABEL): vol.All(cv.string, vol.Length(min=1)),
        vol.Required(ATTR_AMOUNT): vol.Coerce(float),
    }
)
REMOVE_INVESTMENT_SCHEMA = vol.Schema({vol.Required(ATTR_LABEL): cv.string})
SET_FIXED_SCHEMA = vol.Schema({vol.Required(ATTR_VALID_FROM): _month, vol.Required(ATTR_AMOUNT): _AMOUNT})


def _export_file(value: object) -> str:
    name = str(value).strip()
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.suffix != ".csv" or "\\" in name:
        raise vol.Invalid("Use a relative .csv file name inside the configuration folder")
    return name


EXPORT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_FILE_NAME, default=DEFAULT_EXPORT_FILE): _export_file,
        vol.Optional(ATTR_INCLUDE_ROWS, default=False): cv.boolean,
    }
)
REMOVE_FIXED_SCHEMA = vol.Schema({vol.Required(ATTR_VALID_FROM): _month})


def _coordinator(hass: HomeAssistant) -> EnergyLedgerCoordinator:
    entries: list[EnergyLedgerConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    return entries[0].runtime_data.coordinator


async def _apply(hass: HomeAssistant, mutate: Callable[[Ledger], None]) -> None:
    coordinator = _coordinator(hass)
    try:
        await coordinator.async_update_ledger(mutate)
    except LedgerError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="ledger_error",
            translation_placeholders={"error": str(err)},
        ) from err
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        form: FormState = entry.runtime_data.form
        if form.month:
            form.load(coordinator.ledger, form.month)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions."""

    async def set_month(call: ServiceCall) -> None:
        data = dict(call.data)
        month = data.pop(ATTR_MONTH)

        def mutate(ledger: Ledger) -> None:
            entry = ledger.months.setdefault(month, MonthEntry())
            for section, key, _ in FORM_FIELDS:
                name = key if section == "bill" else f"feed_in_{key}"
                if name in data:
                    getattr(entry, section)[key] = data[name]
            for key in ENERGY_FIELDS:
                if key in data:
                    entry.energy[key] = data[key]
            if ATTR_NOTE in data:
                entry.note = data[ATTR_NOTE] or None

        await _apply(hass, mutate)

    async def delete_month(call: ServiceCall) -> None:
        month = call.data[ATTR_MONTH]

        def mutate(ledger: Ledger) -> None:
            if ledger.months.pop(month, None) is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="month_not_found",
                    translation_placeholders={"month": month},
                )

        await _apply(hass, mutate)

    async def add_investment(call: ServiceCall) -> None:
        investment = Investment(
            date=call.data[ATTR_DATE], label=call.data[ATTR_LABEL], amount=call.data[ATTR_AMOUNT]
        )
        await _apply(hass, lambda ledger: ledger.investments.append(investment))

    async def remove_investment(call: ServiceCall) -> None:
        label = call.data[ATTR_LABEL]

        def mutate(ledger: Ledger) -> None:
            remaining = [inv for inv in ledger.investments if inv.label != label]
            if len(remaining) == len(ledger.investments):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="investment_not_found",
                    translation_placeholders={"label": label},
                )
            ledger.investments = remaining

        await _apply(hass, mutate)

    def fixed_handlers(part: str):
        async def set_fixed(call: ServiceCall) -> None:
            valid_from, amount = call.data[ATTR_VALID_FROM], call.data[ATTR_AMOUNT]
            await _apply(hass, lambda ledger: ledger.set_fixed(part, valid_from, amount))

        async def remove_fixed(call: ServiceCall) -> None:
            valid_from = call.data[ATTR_VALID_FROM]

            def mutate(ledger: Ledger) -> None:
                if not ledger.remove_fixed(part, valid_from):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="fixed_not_found",
                        translation_placeholders={"month": valid_from},
                    )

            await _apply(hass, mutate)

        return set_fixed, remove_fixed

    async def export_calculation(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass).async_export(
            call.data[ATTR_FILE_NAME], include_rows=call.data[ATTR_INCLUDE_ROWS]
        )

    async def reload(call: ServiceCall) -> None:
        coordinator = _coordinator(hass)
        try:
            await coordinator.async_load_ledger()
        except LedgerError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="ledger_error",
                translation_placeholders={"error": str(err)},
            ) from err
        await coordinator.async_refresh()
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            form: FormState = entry.runtime_data.form
            if form.month:
                form.load(coordinator.ledger, form.month)

    hass.services.async_register(DOMAIN, SERVICE_SET_MONTH, set_month, schema=SET_MONTH_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_DELETE_MONTH, delete_month, schema=DELETE_MONTH_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ADD_INVESTMENT, add_investment, schema=ADD_INVESTMENT_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_REMOVE_INVESTMENT, remove_investment, schema=REMOVE_INVESTMENT_SCHEMA
    )
    for part in FIXED_PARTS:  # set_grid_fixed, remove_grid_fixed, set_supplier_fixed, ...
        set_fixed, remove_fixed = fixed_handlers(part)
        hass.services.async_register(DOMAIN, f"set_{part}_fixed", set_fixed, schema=SET_FIXED_SCHEMA)
        hass.services.async_register(DOMAIN, f"remove_{part}_fixed", remove_fixed, schema=REMOVE_FIXED_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_EXPORT,
        export_calculation,
        schema=EXPORT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_RELOAD, reload)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EnergyLedgerConfigEntry) -> bool:
    """Set up Energy Ledger from a config entry."""
    coordinator = EnergyLedgerCoordinator(hass, entry)
    try:
        await coordinator.async_load_ledger()
    except (LedgerError, OSError) as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="ledger_error",
            translation_placeholders={"error": str(err)},
        ) from err
    await coordinator.async_config_entry_first_refresh()

    form = FormState()
    today: date = dt_util.now().date()
    previous = month_key(date(today.year - (today.month == 1), (today.month - 2) % 12 + 1, 1))
    form.load(coordinator.ledger, previous)

    entry.runtime_data = EnergyLedgerData(coordinator=coordinator, form=form)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: EnergyLedgerConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: EnergyLedgerConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
