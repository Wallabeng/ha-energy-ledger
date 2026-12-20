"""Coordinator: owns the ledger file, reads energy statistics, computes results."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, timedelta
import logging
from pathlib import Path

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.file import write_utf8_file_atomic

from .const import (
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_LEDGER_FILE,
    CONF_PRODUCTION,
    DOMAIN,
    STAT_BENEFIT,
    STAT_BILL,
    STAT_FEED_IN,
    STAT_NET_COST,
    STAT_PRICE,
    STAT_SELF_CONSUMPTION,
)
from .ledger import (
    Ledger,
    LedgerError,
    MonthEnergy,
    MonthResult,
    Summary,
    compute,
    dump_ledger,
    export_csv,
    export_rows,
    month_key,
    parse_ledger,
    parse_month,
)

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(hours=1)

# statistic key -> (name, unit, unit_class, is_mean, value getter)
_STATISTICS: dict[str, tuple[str, str, str | None, bool, Callable[[MonthResult], float | None]]] = {
    STAT_BENEFIT: ("Energy Ledger PV benefit", "EUR", None, False, lambda r: r.benefit_eur),
    STAT_BILL: ("Energy Ledger bill", "EUR", None, False, lambda r: r.bill_eur),
    STAT_FEED_IN: ("Energy Ledger feed-in compensation", "EUR", None, False, lambda r: r.feed_in_eur),
    STAT_NET_COST: ("Energy Ledger net electricity cost", "EUR", None, False, lambda r: r.net_cost_eur),
    STAT_SELF_CONSUMPTION: (
        "Energy Ledger self-consumption",
        UnitOfEnergy.KILO_WATT_HOUR,
        "energy",
        False,
        lambda r: r.self_consumption_kwh,
    ),
    STAT_PRICE: ("Energy Ledger paid price", "EUR/kWh", None, True, lambda r: r.price_eur_kwh),
}


def statistic_id(key: str) -> str:
    """Return the external statistic id for a statistic key."""
    return f"{DOMAIN}:{key}"


class EnergyLedgerCoordinator(DataUpdateCoordinator[Summary]):
    """Load the ledger, combine it with metered energy and publish results."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.path = Path(hass.config.path(entry.data[CONF_LEDGER_FILE]))
        self.ledger = Ledger()
        self._lock = asyncio.Lock()
        self._published: dict[str, set[str]] | None = None
        self.energy: dict[str, MonthEnergy] = {}

    # ------------------------------------------------------------------
    # Ledger file
    # ------------------------------------------------------------------

    def _read_file(self) -> Ledger:
        if not self.path.exists():
            ledger = Ledger()
            write_utf8_file_atomic(str(self.path), dump_ledger(ledger))
            return ledger
        return parse_ledger(self.path.read_text(encoding="utf-8"))

    async def async_load_ledger(self) -> None:
        """(Re)load the ledger from disk. Raises LedgerError if invalid."""
        async with self._lock:
            self.ledger = await self.hass.async_add_executor_job(self._read_file)

    async def async_update_ledger(self, mutate: Callable[[Ledger], None]) -> None:
        """Apply a change to the ledger, persist it and refresh."""
        async with self._lock:
            # Re-read first so manual edits made since the last load are kept.
            ledger = await self.hass.async_add_executor_job(self._read_file)
            mutate(ledger)
            text = dump_ledger(ledger)
            parse_ledger(text)  # never write something we could not read back
            await self.hass.async_add_executor_job(write_utf8_file_atomic, str(self.path), text)
            self.ledger = ledger
        await self.async_refresh()

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> Summary:
        today = dt_util.now().date()
        try:
            energy = await self._async_fetch_energy(self._first_month(today))
        except Exception as err:  # noqa: BLE001 - recorder errors must not kill the ledger
            _LOGGER.warning("Could not read energy statistics: %s", err)
            energy = {}
        self.energy = energy
        try:
            summary = compute(self.ledger, energy, today)
        except LedgerError as err:
            raise UpdateFailed(str(err)) from err
        self._publish_statistics(summary)
        return summary

    def _first_month(self, today: date) -> date:
        keys = list(self.ledger.months) + [month_key(inv.date) for inv in self.ledger.investments]
        return parse_month(min(keys)) if keys else today.replace(day=1)

    async def _async_fetch_energy(self, first: date) -> dict[str, MonthEnergy]:
        options = self.config_entry.options
        roles = {
            "production_kwh": options.get(CONF_PRODUCTION),
            "import_kwh": options.get(CONF_GRID_IMPORT),
            "export_kwh": options.get(CONF_GRID_EXPORT),
        }
        ids = {entity_id for entity_id in roles.values() if entity_id}
        if not ids:
            return {}
        start = dt_util.start_of_local_day(first)
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            ids,
            "month",
            {"energy": UnitOfEnergy.KILO_WATT_HOUR},
            {"change"},
        )
        result: dict[str, MonthEnergy] = {}
        for role, entity_id in roles.items():
            for row in stats.get(entity_id or "", []):
                change = row.get("change")
                if change is None:
                    continue
                key = month_key(dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date())
                setattr(result.setdefault(key, MonthEnergy()), role, float(change))
        return result

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    async def async_export(self, file_name: str, *, include_rows: bool = False) -> dict:
        """Write the detailed calculation as CSV into the config folder."""
        await self.async_refresh()
        summary = self.data
        rows = export_rows(self.ledger, self.energy, summary)
        path = self.hass.config.path(file_name)
        await self.hass.async_add_executor_job(write_utf8_file_atomic, path, export_csv(rows))
        result: dict = {
            "file": path,
            "months": len(rows),
            "investment_total_eur": round(summary.investment_total_eur, 2),
            "benefit_total_eur": round(summary.benefit_total_eur, 2),
            "open_amount_eur": round(summary.open_amount_eur, 2),
            "missing_months": summary.missing,
            "fixed_periods": {
                part: [{"from": m, "eur": v} for m, v in periods]
                for part, periods in summary.fixed_periods.items()
            },
            "sensors": {
                "production": self.config_entry.options.get(CONF_PRODUCTION),
                "grid_import": self.config_entry.options.get(CONF_GRID_IMPORT),
                "grid_export": self.config_entry.options.get(CONF_GRID_EXPORT),
            },
        }
        if include_rows:
            result["rows"] = [
                {k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()} for row in rows
            ]
        return result

    # ------------------------------------------------------------------
    # External statistics
    # ------------------------------------------------------------------

    def _publish_statistics(self, summary: Summary) -> None:
        published: dict[str, set[str]] = {}
        series: dict[str, list[tuple[str, float]]] = {}
        for key, (_, _, _, _, getter) in _STATISTICS.items():
            values = [(r.month, v) for r in summary.months if (v := getter(r)) is not None]
            series[key] = values
            published[key] = {month for month, _ in values}

        # Clear a series when months disappeared from it (or on first run), so
        # deleted ledger months do not linger in the statistics.
        stale = [
            statistic_id(key)
            for key, months in published.items()
            if self._published is None or not self._published.get(key, set()) <= months
        ]
        if stale:
            get_instance(self.hass).async_clear_statistics(stale)
        self._published = published

        for key, (name, unit, unit_class, is_mean, _) in _STATISTICS.items():
            values = series[key]
            if not values:
                continue
            metadata = StatisticMetaData(
                mean_type=StatisticMeanType.ARITHMETIC if is_mean else StatisticMeanType.NONE,
                has_sum=not is_mean,
                name=name,
                source=DOMAIN,
                statistic_id=statistic_id(key),
                unit_class=unit_class,
                unit_of_measurement=unit,
            )
            rows: list[StatisticData] = []
            total = 0.0
            for month, value in values:
                start = dt_util.start_of_local_day(parse_month(month))
                if is_mean:
                    rows.append(StatisticData(start=start, mean=value, min=value, max=value))
                else:
                    total += value
                    rows.append(StatisticData(start=start, state=value, sum=total))
            async_add_external_statistics(self.hass, metadata, rows)
