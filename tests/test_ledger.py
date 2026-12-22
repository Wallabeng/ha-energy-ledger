"""Unit tests for the pure ledger model and calculations."""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.energy_ledger.ledger import (
    PRICE_ESTIMATE,
    PRICE_MONTH,
    PRICE_TRAILING,
    Investment,
    Ledger,
    LedgerError,
    MonthEnergy,
    MonthEntry,
    add_months,
    compute,
    dump_ledger,
    month_range,
    parse_ledger,
)

SAMPLE = """
version: 1
grid_fixed:
  - {from: 2023-01, eur: 5}
investments:
  - {date: 2024-01-15, label: PV, amount: -1000}
  - {date: "2024-02-01", label: Subsidy, amount: 200}
months:
  "2024-01":
    bill: {grid_eur: 20, grid_fixed_eur: 10, supplier_eur: 30, supplier_kwh: 100}
    feed_in: {oemag_eur: 8, oemag_kwh: 100}
    energy: {production_kwh: 300, import_kwh: 100, export_kwh: 100}
"""


def test_month_helpers() -> None:
    assert add_months(date(2024, 11, 1), 3) == date(2025, 2, 1)
    assert add_months(date(2024, 1, 1), -1) == date(2023, 12, 1)
    assert month_range("2024-11", "2025-02") == ["2024-11", "2024-12", "2025-01", "2025-02"]


def test_parse_and_roundtrip() -> None:
    ledger = parse_ledger(SAMPLE)
    assert ledger.fixed_for("grid", "2024-01") == 5
    assert ledger.fixed_for("supplier", "2024-01") == 0
    assert ledger.setting("min_import_kwh_for_price") == 50
    assert ledger.investments[0] == Investment(date(2024, 1, 15), "PV", -1000)
    assert ledger.months["2024-01"].bill["grid_fixed_eur"] == 10
    again = parse_ledger(dump_ledger(ledger))
    assert again == ledger


def test_empty_text_is_empty_ledger() -> None:
    assert parse_ledger("") == Ledger()


@pytest.mark.parametrize(
    "text",
    [
        "months: {'2024-13': {bill: {grid_eur: 1}}}",
        "months: {'2024-01': {bill: {gird_eur: 1}}}",
        "months: {'2024-01': {bill: {grid_eur: -1}}}",
        "months: {'2024-01': {bill: {grid_eur: abc}}}",
        "investments: [{date: 2024-01-01, amount: 5}]",
        "investments: [{date: nope, label: x, amount: 5}]",
        "settings: {foo: 1}",
        "settings: {default_grid_fixed_eur: 1}",
        "grid_fixed: [{from: 2024-13, eur: 1}]",
        "grid_fixed: [{from: 2024-01}]",
        "grid_fixed: [{from: 2024-01, eur: -1}]",
        "grid_fixed: [{from: 2024-01, eur: 1}, {from: 2024-01, eur: 2}]",
        "grid_fixed: {from: 2024-01, eur: 1}",
        "supplier_fixed: [{from: 2024-01, eur: -2}]",
        "months: {'2024-01': {bill: {supplier_fixed: 1}}}",
        "version: 2",
        "- a list",
        "months: {'2024-01': [1]}",
        "{{{",
    ],
)
def test_invalid_ledgers(text: str) -> None:
    with pytest.raises(LedgerError):
        parse_ledger(text)


def test_compute_basic_month() -> None:
    ledger = parse_ledger(SAMPLE)
    summary = compute(ledger, {}, date(2024, 2, 10))
    jan = summary.months[0]
    assert jan.month == "2024-01" and jan.complete
    # self-consumption = 300 - 100
    assert jan.self_consumption_kwh == 200
    assert jan.consumption_kwh == 300
    # price = (20 + 30 - 10 fixed) / 100 kWh
    assert jan.price_eur_kwh == pytest.approx(0.40)
    assert jan.price_source == PRICE_MONTH
    assert jan.benefit_eur == pytest.approx(200 * 0.40 + 8)
    assert jan.net_cost_eur == pytest.approx(8 - 50)
    assert summary.benefit_total_eur == pytest.approx(88)
    assert summary.investment_total_eur == -800
    assert summary.open_amount_eur == pytest.approx(712)
    assert summary.payback_ratio == pytest.approx(0.11)
    # current month (Feb) has no bill: price & feed-in are estimated
    feb = summary.current
    assert feb is not None and feb.month == "2024-02"
    assert feb.benefit_eur is None  # no energy data for February
    assert summary.missing == []
    # 712 / 88 = 8.1 -> 9 months starting with the current month
    assert summary.break_even == date(2024, 10, 1)
    assert summary.cumulative == [("2024-01", pytest.approx(88))]
    assert summary.projection[0] == ("2024-01", pytest.approx(88))
    assert summary.projection[-1] == ("2024-10", pytest.approx(800))
    assert len(summary.projection) == 10
    assert summary.self_sufficiency_12m == pytest.approx(1 - 100 / 300)
    assert summary.self_consumption_ratio_12m == pytest.approx(200 / 300)


def test_grid_fixed_periods() -> None:
    bill = {"grid_eur": 25, "supplier_kwh": 100}
    ledger = Ledger(
        months={
            "2024-01": MonthEntry(bill=dict(bill)),
            "2024-02": MonthEntry(bill=dict(bill)),
            "2024-03": MonthEntry(bill=dict(bill)),
            "2024-04": MonthEntry(bill={**bill, "grid_fixed_eur": 0}),
        }
    )
    ledger.set_fixed("grid", "2024-03", 15)
    ledger.set_fixed("grid", "2024-02", 5)
    ledger.set_fixed("grid", "2024-03", 10)  # replaces the existing period
    assert [(p.valid_from, p.eur) for p in ledger.fixed["grid"]] == [("2024-02", 5), ("2024-03", 10)]
    assert ledger.fixed_for("grid", "2023-12") == 0
    assert ledger.fixed_for("grid", "2025-01") == 10
    summary = compute(ledger, {}, date(2024, 5, 1))
    prices = [round(r.price_eur_kwh, 2) for r in summary.months[:4]]
    # Jan: no period yet; Feb: 5; Mar: 10; Apr: bill override 0
    assert prices == [0.25, 0.20, 0.15, 0.25]
    assert summary.fixed_current_eur == {"grid": 10, "supplier": 0}
    assert summary.fixed_periods["grid"] == [("2024-02", 5), ("2024-03", 10)]
    assert parse_ledger(dump_ledger(ledger)) == ledger
    assert ledger.remove_fixed("grid", "2024-02")
    assert not ledger.remove_fixed("grid", "2024-02")
    with pytest.raises(LedgerError):
        ledger.set_fixed("community", "2024-01", 1)


def test_supplier_fixed_behaves_like_grid_fixed() -> None:
    bill = {"grid_eur": 10, "supplier_eur": 20, "supplier_kwh": 100}
    ledger = Ledger(
        months={
            "2024-01": MonthEntry(bill=dict(bill)),
            "2024-02": MonthEntry(bill=dict(bill)),
            "2024-03": MonthEntry(bill={**bill, "supplier_fixed_eur": 1}),
        }
    )
    ledger.set_fixed("grid", "2024-01", 4)
    ledger.set_fixed("supplier", "2024-02", 6)
    summary = compute(ledger, {}, date(2024, 4, 1))
    jan, feb, mar = summary.months[:3]
    assert jan.bill_variable_eur == pytest.approx(30 - 4)
    assert feb.bill_variable_eur == pytest.approx(30 - 4 - 6)
    assert mar.bill_variable_eur == pytest.approx(30 - 4 - 1)  # bill override
    assert summary.fixed_current_eur == {"grid": 4, "supplier": 6}
    again = parse_ledger(dump_ledger(ledger))
    assert again == ledger
    assert "supplier_fixed:" in dump_ledger(ledger)


def test_statistics_override_ledger_energy() -> None:
    ledger = parse_ledger(SAMPLE)
    energy = {"2024-01": MonthEnergy(production_kwh=500, import_kwh=None, export_kwh=200)}
    jan = compute(ledger, energy, date(2024, 2, 1)).months[0]
    assert jan.production_kwh == 500
    assert jan.export_kwh == 200
    assert jan.import_kwh == 100  # falls back to ledger
    assert jan.self_consumption_kwh == 300


def test_low_import_uses_trailing_price_and_estimates() -> None:
    ledger = Ledger(
        months={
            "2024-01": MonthEntry(
                bill={"supplier_eur": 60, "supplier_kwh": 200},
                feed_in={"oemag_eur": 10, "oemag_kwh": 100},
            ),
            "2024-02": MonthEntry(bill={"supplier_eur": 10, "supplier_kwh": 10}),
        }
    )
    energy = {
        "2024-02": MonthEnergy(production_kwh=400, import_kwh=10, export_kwh=200),
        "2024-03": MonthEnergy(production_kwh=500, import_kwh=5, export_kwh=300),
    }
    summary = compute(ledger, energy, date(2024, 3, 15))
    jan, feb, mar = summary.months
    assert feb.price_source == PRICE_TRAILING
    assert feb.price_eur_kwh == pytest.approx(70 / 210)
    # February has no feed-in statement: estimated at 0.10 EUR/kWh
    assert feb.feed_in_estimated
    assert feb.feed_in_eur == pytest.approx(20)
    assert feb.net_cost_eur is None
    assert mar.price_source == PRICE_ESTIMATE
    assert mar.price_eur_kwh == pytest.approx(70 / 210)
    assert summary.current is mar
    # January has a bill but no production data -> missing benefit
    assert summary.missing == ["2024-01"]


def test_export_falls_back_to_billed_feed_in_kwh() -> None:
    ledger = Ledger(
        months={
            "2024-01": MonthEntry(
                bill={"supplier_eur": 50, "supplier_kwh": 100},
                feed_in={"oemag_eur": 5, "oemag_kwh": 40, "community_kwh": 10},
                energy={"production_kwh": 100},
            )
        }
    )
    jan = compute(ledger, {}, date(2024, 2, 1)).months[0]
    assert jan.export_kwh == 50
    assert jan.self_consumption_kwh == 50


def test_break_even_reached_in_past() -> None:
    ledger = Ledger(
        investments=[Investment(date(2024, 1, 1), "PV", -100)],
        months={
            f"2024-0{m}": MonthEntry(
                bill={"supplier_eur": 10, "supplier_kwh": 100},
                feed_in={"oemag_eur": 60, "oemag_kwh": 100},
                energy={"production_kwh": 100, "export_kwh": 100, "import_kwh": 100},
            )
            for m in (1, 2, 3)
        },
    )
    summary = compute(ledger, {}, date(2024, 5, 1))
    assert summary.open_amount_eur == 0
    assert summary.break_even == date(2024, 2, 1)
    assert summary.payback_ratio == pytest.approx(1.8)


def test_no_data() -> None:
    summary = compute(Ledger(), {}, date(2024, 5, 1))
    assert summary.payback_ratio is None
    assert summary.break_even is None
    assert summary.last_complete is None
    assert [r.month for r in summary.months] == ["2024-05"]


def test_example_ledger_is_valid() -> None:
    from pathlib import Path

    text = (Path(__file__).parent.parent / "examples" / "energy_ledger.example.yaml").read_text()
    ledger = parse_ledger(text)
    assert len(ledger.months) == 3
    assert sum(inv.amount for inv in ledger.investments) == -15500


def test_missing_fields() -> None:
    bill = {"grid_eur": 20, "supplier_eur": 30, "supplier_kwh": 100, "community_eur": 3, "community_kwh": 9}
    feed = {"oemag_eur": 8, "oemag_kwh": 100, "community_eur": 2, "community_kwh": 20}
    all_feed = [f"feed_in_{key}" for key in feed]
    no_community = {k: v for k, v in bill.items() if not k.startswith("community")}
    ledger = Ledger(
        months={
            "2024-01": MonthEntry(bill=dict(bill)),  # before PV: no feed-in expected
            "2024-02": MonthEntry(bill=no_community, feed_in={"oemag_eur": 8, "oemag_kwh": 100}),
            "2024-04": MonthEntry(bill={**no_community, "community_eur": 3}),
            # 0 EUR: nothing billed, no kWh needed
            "2024-05": MonthEntry(bill={**no_community, "community_eur": 0}, feed_in=dict(feed)),
        }
    )
    summary = compute(ledger, {}, date(2024, 6, 10))
    assert {r.month: r.missing_fields for r in summary.months} == {
        "2024-01": [],
        "2024-02": ["community_eur", "community_kwh", "feed_in_community_eur", "feed_in_community_kwh"],
        "2024-03": [*bill, *all_feed],
        "2024-04": ["community_kwh", *all_feed],
        "2024-05": [],
        "2024-06": [],  # current month: not due yet
    }
    # metered production means that feed-in is expected
    summary = compute(ledger, {"2024-01": MonthEnergy(production_kwh=10)}, date(2024, 6, 10))
    assert summary.months[0].missing_fields == all_feed


def test_export_rows_and_csv() -> None:
    import csv
    import io

    from custom_components.energy_ledger.ledger import EXPORT_COLUMNS, export_csv, export_rows

    ledger = parse_ledger(SAMPLE)
    energy = {"2024-01": MonthEnergy(production_kwh=320, import_kwh=None, export_kwh=None)}
    summary = compute(ledger, energy, date(2024, 2, 10))
    rows = export_rows(ledger, energy, summary)
    jan = rows[0]
    assert set(jan) == set(EXPORT_COLUMNS)
    assert jan["stat_production_kwh"] == 320
    assert jan["ledger_production_kwh"] == 300
    assert jan["production_source"] == "statistics"
    assert jan["import_source"] == "ledger"
    assert jan["grid_fixed_eur"] == 10 and jan["grid_fixed_source"] == "bill"
    assert jan["supplier_fixed_eur"] == 0 and jan["supplier_fixed_source"] == "none"
    assert jan["bill_variable_eur"] == pytest.approx(40)
    assert jan["price_basis_months"] == "2024-01"
    assert jan["benefit_self_consumption_eur"] == pytest.approx(220 * 0.40)
    assert jan["benefit_eur"] == pytest.approx(220 * 0.40 + 8)
    assert jan["cumulative_benefit_eur"] == pytest.approx(96)
    feb = rows[1]
    assert feb["complete"] is False and feb["price_source"] == "estimate"

    parsed = list(csv.DictReader(io.StringIO(export_csv(rows))))
    assert len(parsed) == 2
    assert list(parsed[0]) == list(EXPORT_COLUMNS)
    assert float(parsed[0]["price_eur_kwh"]) == pytest.approx(0.4)
    assert parsed[1]["benefit_eur"] == ""


def test_applied_fixed() -> None:
    ledger = parse_ledger(
        "grid_fixed: [{from: 2024-02, eur: 5}]\n"
        "months: {'2024-03': {bill: {grid_eur: 20, grid_fixed_eur: 7}}}"
    )
    assert ledger.applied_fixed("grid", "2024-01") == (0, "none")
    assert ledger.applied_fixed("grid", "2024-02") == (5, "period")
    assert ledger.applied_fixed("grid", "2024-03") == (7, "bill")
