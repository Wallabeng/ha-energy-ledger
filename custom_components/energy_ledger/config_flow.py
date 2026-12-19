"""Config flow for Energy Ledger."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

import voluptuous as vol

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_LEDGER_FILE,
    CONF_PRODUCTION,
    DEFAULT_LEDGER_FILE,
    DOMAIN,
)
from .ledger import LedgerError, parse_ledger

_ENERGY_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.ENERGY)
)


def _entities_schema(defaults: dict[str, Any]) -> dict[vol.Marker, Any]:
    return {
        vol.Required(CONF_PRODUCTION, default=defaults.get(CONF_PRODUCTION, vol.UNDEFINED)): _ENERGY_SENSOR,
        vol.Required(CONF_GRID_IMPORT, default=defaults.get(CONF_GRID_IMPORT, vol.UNDEFINED)): _ENERGY_SENSOR,
        vol.Required(CONF_GRID_EXPORT, default=defaults.get(CONF_GRID_EXPORT, vol.UNDEFINED)): _ENERGY_SENSOR,
    }


def _valid_file_name(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        not path.is_absolute()
        and ".." not in path.parts
        and path.suffix in (".yaml", ".yml")
        and "\\" not in name
    )


class EnergyLedgerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the ledger file and the energy sensors."""
        errors: dict[str, str] = {}
        if user_input is not None:
            file_name = user_input[CONF_LEDGER_FILE].strip()
            if not _valid_file_name(file_name):
                errors[CONF_LEDGER_FILE] = "invalid_file_name"
            elif not await self.hass.async_add_executor_job(self._existing_file_ok, file_name):
                errors[CONF_LEDGER_FILE] = "invalid_ledger"
            else:
                return self.async_create_entry(
                    title="Energy Ledger",
                    data={CONF_LEDGER_FILE: file_name},
                    options={k: v for k, v in user_input.items() if k != CONF_LEDGER_FILE},
                )

        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_LEDGER_FILE, default=defaults.get(CONF_LEDGER_FILE, DEFAULT_LEDGER_FILE)
                ): selector.TextSelector(),
                **_entities_schema(defaults),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    def _existing_file_ok(self, file_name: str) -> bool:
        """Return False if the file exists but is not a valid ledger."""
        path = self.hass.config.path(file_name)
        try:
            with open(path, encoding="utf-8") as handle:
                parse_ledger(handle.read())
        except FileNotFoundError:
            return True
        except (OSError, LedgerError):
            return False
        return True

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return EnergyLedgerOptionsFlow()


class EnergyLedgerOptionsFlow(OptionsFlow):
    """Change the energy sensors."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the sensor selection."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(_entities_schema(dict(self.config_entry.options))),
        )
