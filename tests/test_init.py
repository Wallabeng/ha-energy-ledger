"""Integration tests: config flow, setup, sensors, form, actions, statistics."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
import voluptuous as vol

from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.energy_ledger.const import (
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_LEDGER_FILE,
    CONF_PRODUCTION,
    DOMAIN,
)
from custom_components.energy_ledger.ledger import parse_ledger

LEDGER = """
version: 1
investments:
  - {date: "2024-01-01", label: PV, amount: -1000}
months:
  "2024-01":
    bill: {grid_eur: 20, grid_fixed_eur: 10, supplier_eur: 30, supplier_kwh: 100}
    feed_in: {oemag_eur: 8, oemag_kwh: 100}
    energy: {production_kwh: 300, import_kwh: 100, export_kwh: 100}
"""

OPTIONS = {
    CONF_PRODUCTION: "sensor.pv_energy",
    CONF_GRID_IMPORT: "sensor.grid_import",
    CONF_GRID_EXPORT: "sensor.grid_export",
}


@pytest.fixture(autouse=True)
def auto_enable(recorder_mock: Recorder, enable_custom_integrations: None) -> None:
    """Start the recorder (before hass) and allow loading the custom integration."""


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Use a temporary configuration folder."""
    hass.config.config_dir = str(tmp_path)
    hass.config.time_zone = "Europe/Vienna"
    return tmp_path


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """A config entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Energy Ledger",
        data={CONF_LEDGER_FILE: "energy_ledger.yaml"},
        options=OPTIONS,
    )
    entry.add_to_hass(hass)
    return entry


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}")
    assert entity_id, key
    return entity_id


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_config_flow(recorder_mock: Recorder, hass: HomeAssistant, config_dir: Path) -> None:
    """The user step creates an entry with file name and sensor options."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LEDGER_FILE: "../evil.yaml", **OPTIONS}
    )
    assert result["errors"] == {CONF_LEDGER_FILE: "invalid_file_name"}

    (config_dir / "broken.yaml").write_text("months: [1]")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LEDGER_FILE: "broken.yaml", **OPTIONS}
    )
    assert result["errors"] == {CONF_LEDGER_FILE: "invalid_ledger"}

    with patch("custom_components.energy_ledger.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_LEDGER_FILE: "energy_ledger.yaml", **OPTIONS}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_LEDGER_FILE: "energy_ledger.yaml"}
    assert result["options"] == OPTIONS


async def test_options_flow(
    recorder_mock: Recorder, hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    """The options flow changes the sensors."""
    await _setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    new = {**OPTIONS, CONF_PRODUCTION: "sensor.other_pv"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], new)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == new
    assert entry.state is ConfigEntryState.LOADED


async def test_creates_missing_ledger_file(
    recorder_mock: Recorder, hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    """A missing ledger file is created."""
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert parse_ledger((config_dir / "energy_ledger.yaml").read_text()).months == {}


async def test_invalid_ledger_retries(
    recorder_mock: Recorder, hass: HomeAssistant, config_dir: Path, entry: MockConfigEntry
) -> None:
    """An invalid ledger file puts the entry into setup-retry."""
    (config_dir / "energy_ledger.yaml").write_text("months: {'2024-01': {bill: {x: 1}}}")
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_sensors_form_actions_and_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_dir: Path,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Full round trip: sensors, statistics, form entities and actions."""
    freezer.move_to("2024-02-10 12:00:00+01:00")
    path = config_dir / "energy_ledger.yaml"
    path.write_text(LEDGER)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "number", DOMAIN, f"{entry.entry_id}_form_bill_grid_fixed_eur", config_entry=entry
    )
    await _setup(hass, entry)
    assert registry.async_get(old.entity_id) is None  # field dropped from the form

    def state(domain: str, key: str):
        return hass.states.get(_entity_id(hass, entry, domain, key))

    # January: self-consumption 200 kWh * 0.40 EUR/kWh + 8 EUR feed-in = 88 EUR
    assert float(state("sensor", "benefit_total").state) == pytest.approx(88)
    assert state("sensor", "benefit_total").attributes["cumulative"] == [["2024-01", 88.0]]
    assert state("sensor", "benefit_total").attributes["projection"][-1] == ["2024-12", 1000.0]
    assert float(state("sensor", "price_last_month").state) == pytest.approx(0.40)
    assert state("sensor", "price_last_month").attributes["month"] == "2024-01"
    assert float(state("sensor", "net_cost_last_month").state) == pytest.approx(-42)
    assert float(state("sensor", "open_amount").state) == pytest.approx(912)
    assert float(state("sensor", "payback").state) == pytest.approx(8.8)
    assert state("sensor", "break_even").state == "2024-12-01"
    assert float(state("sensor", "self_sufficiency").state) == pytest.approx(66.7)

    # External statistics were published
    await async_wait_recording_done(hass)
    stats = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.parse_datetime("2023-12-01T00:00:00+01:00"),
        None,
        {"energy_ledger:benefit", "energy_ledger:price"},
        "month",
        None,
        {"change", "mean"},
    )
    assert stats["energy_ledger:benefit"][0]["change"] == pytest.approx(88)
    assert stats["energy_ledger:price"][0]["mean"] == pytest.approx(0.40)

    # The form is preloaded with the previous month (January)
    month = _entity_id(hass, entry, "select", "form_month")
    grid = _entity_id(hass, entry, "number", "form_bill_grid_eur")
    oemag = _entity_id(hass, entry, "number", "form_feed_in_oemag_eur")
    save = _entity_id(hass, entry, "button", "form_save")
    assert hass.states.get(month).state == "2024-01 ⚠️"  # energy community data missing
    assert float(hass.states.get(grid).state) == 20

    # Saving keeps the fixed-part override, which is not in the form ...
    await hass.services.async_call("number", "set_value", {"entity_id": grid, "value": 21}, True)
    await hass.services.async_call("button", "press", {"entity_id": save}, True)
    bill = parse_ledger(path.read_text()).months["2024-01"].bill
    assert bill == {"grid_eur": 21, "grid_fixed_eur": 10, "supplier_eur": 30, "supplier_kwh": 100}
    # ... and set_month can still change it
    await hass.services.async_call(
        DOMAIN, "set_month", {"month": "2024-01", "grid_eur": 20, "grid_fixed_eur": 9}, True
    )
    assert parse_ledger(path.read_text()).months["2024-01"].bill["grid_fixed_eur"] == 9
    await hass.services.async_call(DOMAIN, "set_month", {"month": "2024-01", "grid_fixed_eur": 10}, True)

    # Enter February's bill through the form
    await hass.services.async_call("select", "select_option", {"entity_id": month, "option": "2024-02"}, True)
    assert hass.states.get(grid).state == "unknown"
    await hass.services.async_call("number", "set_value", {"entity_id": grid, "value": 33.5}, True)
    await hass.services.async_call("number", "set_value", {"entity_id": oemag, "value": 4.2}, True)
    await hass.services.async_call("button", "press", {"entity_id": save}, True)
    stored = parse_ledger(path.read_text())
    assert stored.months["2024-02"].bill == {"grid_eur": 33.5}
    assert stored.months["2024-02"].feed_in == {"oemag_eur": 4.2}

    # Manual edit + reload is picked up, and set_month merges fields
    path.write_text(path.read_text().replace("grid_eur: 33.5", "grid_eur: 40.0"))
    await hass.services.async_call(DOMAIN, "reload", {}, True)
    assert float(hass.states.get(grid).state) == 40
    await hass.services.async_call(
        DOMAIN, "set_month", {"month": "2024-02", "supplier_eur": 12, "note": "test"}, True
    )
    stored = parse_ledger(path.read_text())
    assert stored.months["2024-02"].bill == {"grid_eur": 40.0, "supplier_eur": 12}
    assert stored.months["2024-02"].note == "test"

    # Fixed supplier part behaves the same
    await hass.services.async_call(DOMAIN, "set_supplier_fixed", {"valid_from": "2024-02", "amount": 3}, True)
    assert float(state("sensor", "supplier_fixed_current").state) == 3
    await hass.services.async_call(DOMAIN, "remove_supplier_fixed", {"valid_from": "2024-02"}, True)
    assert float(state("sensor", "supplier_fixed_current").state) == 0

    # Fixed grid part over time
    await hass.services.async_call(DOMAIN, "set_grid_fixed", {"valid_from": "2023-06", "amount": 5}, True)
    assert float(state("sensor", "grid_fixed_current").state) == 5
    assert state("sensor", "grid_fixed_current").attributes["periods"] == [{"from": "2023-06", "eur": 5.0}]
    # January has its own grid_fixed_eur (10) on the bill, so its price is unchanged
    assert float(state("sensor", "price_last_month").state) == pytest.approx(0.40)
    await hass.services.async_call(DOMAIN, "remove_grid_fixed", {"valid_from": "2023-06"}, True)
    assert float(state("sensor", "grid_fixed_current").state) == 0
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "remove_grid_fixed", {"valid_from": "2023-06"}, True)

    # February is over: it is marked as incomplete until its data is entered
    freezer.move_to("2024-03-10 12:00:00+01:00")
    await hass.services.async_call(DOMAIN, "reload", {}, True)
    marked = hass.states.get(month)
    assert marked.state == "2024-02 ⚠️"
    assert marked.attributes["options"][:3] == ["2024-03", "2024-02 ⚠️", "2024-01 ⚠️"]
    assert marked.attributes["month"] == "2024-02"
    assert marked.attributes["missing_fields"] == [
        "supplier_kwh",
        "community_eur",
        "community_kwh",
        "feed_in_oemag_kwh",
        "feed_in_community_eur",
        "feed_in_community_kwh",
    ]
    assert marked.attributes["incomplete_months"] == ["2024-01", "2024-02"]
    assert marked.attributes["supplier_fixed_eur"] == 0
    await hass.services.async_call(
        DOMAIN, "set_month", {"month": "2024-01", "community_eur": 0, "feed_in_community_eur": 0}, True
    )
    assert hass.states.get(month).attributes["incomplete_months"] == ["2024-02"]
    await hass.services.async_call("select", "select_option", {"entity_id": month, "option": "2024-01"}, True)
    assert hass.states.get(month).attributes["missing_fields"] == []
    await hass.services.async_call(
        "select", "select_option", {"entity_id": month, "option": "2024-02 ⚠️"}, True
    )
    assert float(hass.states.get(grid).state) == 40
    for key, value in (
        ("form_bill_supplier_kwh", 60),
        ("form_bill_community_eur", 0),
        ("form_feed_in_oemag_kwh", 50),
        ("form_feed_in_community_eur", 0),
    ):
        field = _entity_id(hass, entry, "number", key)
        await hass.services.async_call("number", "set_value", {"entity_id": field, "value": value}, True)
    await hass.services.async_call("button", "press", {"entity_id": save}, True)
    assert hass.states.get(month).state == "2024-02"
    freezer.move_to("2024-02-10 12:00:00+01:00")
    await hass.services.async_call(DOMAIN, "reload", {}, True)

    # Investments
    await hass.services.async_call(
        DOMAIN, "add_investment", {"date": "2024-02-01", "label": "Subsidy", "amount": 300}, True
    )
    assert float(state("sensor", "investment_total").state) == -700
    await hass.services.async_call(DOMAIN, "remove_investment", {"label": "Subsidy"}, True)
    assert float(state("sensor", "investment_total").state) == -1000
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "remove_investment", {"label": "nope"}, True)

    # Export of the detailed calculation (action with response + button)
    response = await hass.services.async_call(
        DOMAIN, "export_calculation", {}, blocking=True, return_response=True
    )
    export = config_dir / "energy_ledger_export.csv"
    assert response["file"] == str(export)
    assert response["months"] == 2
    assert "rows" not in response
    with_rows = await hass.services.async_call(
        DOMAIN, "export_calculation", {"include_rows": True}, blocking=True, return_response=True
    )
    assert with_rows["rows"][0]["month"] == "2024-01"
    assert with_rows["rows"][0]["benefit_eur"] == pytest.approx(88)
    lines = export.read_text().splitlines()
    assert lines[0].startswith("month,complete,bill_grid_eur")
    assert lines[1].startswith("2024-01,True,20.0")
    export.unlink()
    await hass.services.async_call(
        "button", "press", {"entity_id": _entity_id(hass, entry, "button", "export")}, True
    )
    assert export.exists()
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "export_calculation", {"file_name": "../x.csv"}, True)

    # Delete a month
    await hass.services.async_call(DOMAIN, "delete_month", {"month": "2024-02"}, True)
    assert "2024-02" not in parse_ledger(path.read_text()).months
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "delete_month", {"month": "2024-02"}, True)


async def test_energy_from_recorder_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_dir: Path,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Metered energy comes from the configured sensors' long-term statistics."""
    freezer.move_to("2024-03-10 12:00:00+01:00")
    (config_dir / "energy_ledger.yaml").write_text(LEDGER)

    def rows(values: list[tuple[str, float]]):
        return [{"start": dt_util.parse_datetime(ts), "state": s, "sum": s} for ts, s in values]

    for entity_id, values in (
        # hourly rows; February's change = last sum in Feb - last sum before Feb
        ("sensor.pv_energy", [("2024-01-31T23:00:00+01:00", 1000), ("2024-02-29T23:00:00+01:00", 1600)]),
        ("sensor.grid_import", [("2024-01-31T23:00:00+01:00", 500), ("2024-02-29T23:00:00+01:00", 550)]),
        ("sensor.grid_export", [("2024-01-31T23:00:00+01:00", 300), ("2024-02-29T23:00:00+01:00", 500)]),
    ):
        async_import_statistics(
            hass,
            {
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": None,
                "source": "recorder",
                "statistic_id": entity_id,
                "unit_class": "energy",
                "unit_of_measurement": "kWh",
            },
            rows(values),
        )
    await async_wait_recording_done(hass)

    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    feb = next(r for r in coordinator.data.months if r.month == "2024-02")
    assert feb.production_kwh == pytest.approx(600)
    assert feb.import_kwh == pytest.approx(50)
    assert feb.export_kwh == pytest.approx(200)
    assert feb.self_consumption_kwh == pytest.approx(400)
    # February has no bill: price is estimated from January, feed-in from January's rate
    assert feb.price_source == "estimate"
    assert feb.feed_in_estimated
    assert feb.benefit_eur == pytest.approx(400 * 0.40 + 200 * 0.08)
