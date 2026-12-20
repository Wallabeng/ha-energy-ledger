"""Sensors exposing the calculated ledger figures."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import EnergyLedgerConfigEntry
from .coordinator import EnergyLedgerCoordinator
from .entity import EnergyLedgerEntity
from .ledger import FIXED_PARTS, MonthResult, Summary

EUR = "EUR"


def _pct(value: float | None) -> float | None:
    return round(value * 100, 1) if value is not None else None


def _month_attrs(result: MonthResult | None) -> dict[str, Any]:
    if result is None:
        return {}
    return {
        "month": result.month,
        "price_source": result.price_source,
        "feed_in_estimated": result.feed_in_estimated,
    }


@dataclass(frozen=True, kw_only=True)
class LedgerSensorDescription(SensorEntityDescription):
    """Describes an Energy Ledger sensor."""

    value_fn: Callable[[Summary], float | date | None]
    attrs_fn: Callable[[Summary], dict[str, Any]] = lambda _: {}


def _last(fn: Callable[[MonthResult], float | None]) -> Callable[[Summary], float | None]:
    return lambda s: fn(s.last_complete) if s.last_complete else None


def _current(fn: Callable[[MonthResult], float | None]) -> Callable[[Summary], float | None]:
    return lambda s: fn(s.current) if s.current else None


SENSORS: tuple[LedgerSensorDescription, ...] = (
    LedgerSensorDescription(
        key="price_last_month",
        native_unit_of_measurement=f"{EUR}/kWh",
        suggested_display_precision=3,
        value_fn=_last(lambda r: r.price_eur_kwh),
        attrs_fn=lambda s: _month_attrs(s.last_complete),
    ),
    LedgerSensorDescription(
        key="benefit_last_month",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=_last(lambda r: r.benefit_eur),
        attrs_fn=lambda s: _month_attrs(s.last_complete),
    ),
    LedgerSensorDescription(
        key="benefit_current_month",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=_current(lambda r: r.benefit_eur),
        attrs_fn=lambda s: _month_attrs(s.current),
    ),
    LedgerSensorDescription(
        key="net_cost_last_month",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=_last(lambda r: r.net_cost_eur),
        attrs_fn=lambda s: _month_attrs(s.last_complete),
    ),
    LedgerSensorDescription(
        key="benefit_total",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=lambda s: s.benefit_total_eur,
        attrs_fn=lambda s: {
            "missing_months": s.missing,
            "cumulative": [[m, round(v, 2)] for m, v in s.cumulative],
            "projection": [[m, round(v, 2)] for m, v in s.projection],
        },
    ),
    LedgerSensorDescription(
        key="investment_total",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=lambda s: s.investment_total_eur,
    ),
    LedgerSensorDescription(
        key="open_amount",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=lambda s: s.open_amount_eur,
    ),
    LedgerSensorDescription(
        key="payback",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda s: _pct(s.payback_ratio),
    ),
    LedgerSensorDescription(
        key="avg_monthly_benefit",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement=EUR,
        suggested_display_precision=2,
        value_fn=lambda s: s.avg_monthly_benefit_eur,
    ),
    LedgerSensorDescription(
        key="break_even",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda s: s.break_even,
    ),
    *(
        LedgerSensorDescription(
            key=f"{part}_fixed_current",
            device_class=SensorDeviceClass.MONETARY,
            native_unit_of_measurement=EUR,
            suggested_display_precision=2,
            value_fn=lambda s, part=part: s.fixed_current_eur.get(part),
            attrs_fn=lambda s, part=part: {
                "periods": [{"from": m, "eur": v} for m, v in s.fixed_periods.get(part, [])]
            },
        )
        for part in FIXED_PARTS
    ),
    LedgerSensorDescription(
        key="self_sufficiency",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda s: _pct(s.self_sufficiency_12m),
    ),
    LedgerSensorDescription(
        key="self_consumption_ratio",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda s: _pct(s.self_consumption_ratio_12m),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyLedgerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(LedgerSensor(coordinator, entry.entry_id, d) for d in SENSORS)


class LedgerSensor(CoordinatorEntity[EnergyLedgerCoordinator], EnergyLedgerEntity, SensorEntity):
    """A calculated ledger figure."""

    entity_description: LedgerSensorDescription
    # chart data for dashboards; kept out of the recorder database
    _unrecorded_attributes = frozenset({"cumulative", "projection"})

    def __init__(
        self,
        coordinator: EnergyLedgerCoordinator,
        entry_id: str,
        description: LedgerSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        CoordinatorEntity.__init__(self, coordinator)
        EnergyLedgerEntity.__init__(self, entry_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | date | None:
        """Return the value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra attributes."""
        return self.entity_description.attrs_fn(self.coordinator.data)
