"""Ledger model, YAML persistence and calculations.

This module is pure Python (plus PyYAML, which ships with Home Assistant) and
has no Home Assistant imports, so all business logic can be unit-tested in
isolation.

Terminology
-----------
* **bill**     - the monthly electricity bill (grid operator, supplier and
                 energy community) in EUR, plus the billed kWh.
* **feed-in**  - the compensation received for exported energy (OeMAG and
                 energy community) in EUR and kWh.
* **price**    - the *actually paid* variable price per kWh of a month:
                 ``(bill total - fixed grid part) / billed kWh``.
* **benefit**  - what the PV system was worth in a month:
                 ``self-consumed kWh * price + feed-in EUR``.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date
import io
import math
import re
from typing import Any

import yaml

LEDGER_VERSION = 1

BILL_FIELDS: tuple[str, ...] = (
    "grid_eur",
    "grid_fixed_eur",
    "supplier_eur",
    "supplier_fixed_eur",
    "community_eur",
    "supplier_kwh",
    "community_kwh",
)
FEED_IN_FIELDS: tuple[str, ...] = (
    "oemag_eur",
    "oemag_kwh",
    "community_eur",
    "community_kwh",
)
ENERGY_FIELDS: tuple[str, ...] = ("production_kwh", "import_kwh", "export_kwh")

DEFAULT_SETTINGS: dict[str, float] = {
    # Bills with less billed import than this use the trailing 12-month price,
    # because fixed fees make the per-kWh price meaningless for tiny volumes.
    "min_import_kwh_for_price": 50.0,
}

# Fixed (consumption-independent) parts of the bill that PV self-consumption does
# not avoid. Each is kept as periods in the ledger key ``<part>_fixed`` and can be
# overridden per bill by ``<part>_fixed_eur``.
FIXED_PARTS: tuple[str, ...] = ("grid", "supplier")

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

MAX_PROJECTION_MONTHS = 360

PRICE_MONTH = "month"
PRICE_TRAILING = "trailing"
PRICE_ESTIMATE = "estimate"


class LedgerError(ValueError):
    """Raised when a ledger file is malformed."""


# --------------------------------------------------------------------------
# Month helpers
# --------------------------------------------------------------------------


def month_key(value: date) -> str:
    """Return the ``YYYY-MM`` key of a date."""
    return f"{value.year:04d}-{value.month:02d}"


def parse_month(key: str) -> date:
    """Parse a ``YYYY-MM`` key into the first day of that month."""
    if not isinstance(key, str) or not _MONTH_RE.match(key):
        raise LedgerError(f"Invalid month '{key}', expected YYYY-MM")
    return date(int(key[:4]), int(key[5:7]), 1)


def add_months(value: date, months: int) -> date:
    """Return the first day of the month ``months`` after ``value``."""
    index = value.year * 12 + (value.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def month_range(first: str, last: str) -> list[str]:
    """Return all month keys from ``first`` to ``last`` inclusive."""
    start, end = parse_month(first), parse_month(last)
    keys: list[str] = []
    while start <= end:
        keys.append(month_key(start))
        start = add_months(start, 1)
    return keys


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------


@dataclass
class Investment:
    """A one-off investment (negative) or subsidy (positive)."""

    date: date
    label: str
    amount: float


@dataclass
class MonthEntry:
    """Manually maintained data of one month."""

    bill: dict[str, float] = field(default_factory=dict)
    feed_in: dict[str, float] = field(default_factory=dict)
    energy: dict[str, float] = field(default_factory=dict)
    note: str | None = None

    def is_empty(self) -> bool:
        """Return True if the entry holds no data."""
        return not (self.bill or self.feed_in or self.energy or self.note)


@dataclass
class FixedPeriod:
    """A fixed part in EUR/month, valid from a month on until the next period."""

    valid_from: str
    eur: float


def _empty_fixed() -> dict[str, list[FixedPeriod]]:
    return {part: [] for part in FIXED_PARTS}


@dataclass
class Ledger:
    """The complete ledger."""

    settings: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    fixed: dict[str, list[FixedPeriod]] = field(default_factory=_empty_fixed)
    investments: list[Investment] = field(default_factory=list)
    months: dict[str, MonthEntry] = field(default_factory=dict)

    def setting(self, key: str) -> float:
        """Return a setting, falling back to its default."""
        return float(self.settings.get(key, DEFAULT_SETTINGS[key]))

    def fixed_for(self, part: str, month: str) -> float:
        """Return the fixed ``part`` valid in ``month`` (0 before the first period)."""
        value = 0.0
        for period in sorted(self.fixed.get(part, []), key=lambda p: p.valid_from):
            if period.valid_from <= month:
                value = period.eur
        return value

    def applied_fixed(self, part: str, month: str) -> tuple[float, str]:
        """Return the fixed ``part`` of ``month`` and its source (bill | period | none)."""
        entry = self.months.get(month)
        if entry and f"{part}_fixed_eur" in entry.bill:
            return entry.bill[f"{part}_fixed_eur"], "bill"
        has_period = any(p.valid_from <= month for p in self.fixed.get(part, []))
        return self.fixed_for(part, month), "period" if has_period else "none"

    def set_fixed(self, part: str, valid_from: str, eur: float) -> None:
        """Add or replace the period of ``part`` starting at ``valid_from``."""
        if part not in FIXED_PARTS:
            raise LedgerError(f"Unknown fixed part '{part}'")
        parse_month(valid_from)
        periods = [p for p in self.fixed.get(part, []) if p.valid_from != valid_from]
        periods.append(FixedPeriod(valid_from, eur))
        self.fixed[part] = sorted(periods, key=lambda p: p.valid_from)

    def remove_fixed(self, part: str, valid_from: str) -> bool:
        """Remove the period of ``part`` starting at ``valid_from``; False if none."""
        periods = self.fixed.get(part, [])
        remaining = [p for p in periods if p.valid_from != valid_from]
        self.fixed[part] = remaining
        return len(remaining) != len(periods)


# --------------------------------------------------------------------------
# YAML persistence
# --------------------------------------------------------------------------

LEDGER_HEADER = """\
# Energy Ledger - maintained by the Home Assistant "energy_ledger" integration.
# You may edit this file by hand; call the energy_ledger.reload action afterwards.
# Comments are not preserved when Home Assistant writes the file.
#
# months.<YYYY-MM>.bill:     grid_eur, grid_fixed_eur, supplier_eur, supplier_fixed_eur,
#                            community_eur, supplier_kwh, community_kwh
#                            (*_fixed_eur only if different from the period value)
# months.<YYYY-MM>.feed_in:  oemag_eur, oemag_kwh, community_eur, community_kwh
# months.<YYYY-MM>.energy:   production_kwh, import_kwh, export_kwh
#                            (fallback only - Home Assistant statistics win)
# grid_fixed / supplier_fixed: fixed part (EUR/month) valid from a month on;
#              a bill's own grid_fixed_eur / supplier_fixed_eur overrides it
# investments: negative amount = expense, positive amount = subsidy
"""


def _number(value: Any, where: str, *, allow_negative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerError(f"{where}: expected a number, got {value!r}")
    if not math.isfinite(value):
        raise LedgerError(f"{where}: expected a finite number")
    if value < 0 and not allow_negative:
        raise LedgerError(f"{where}: must not be negative")
    return float(value)


def _section(raw: Any, fields: tuple[str, ...], where: str) -> dict[str, float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise LedgerError(f"{where}: expected a mapping")
    unknown = set(raw) - set(fields)
    if unknown:
        raise LedgerError(f"{where}: unknown field(s) {', '.join(sorted(map(str, unknown)))}")
    return {key: _number(value, f"{where}.{key}") for key, value in raw.items() if value is not None}


def _parse_date(value: Any, where: str) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise LedgerError(f"{where}: expected a date YYYY-MM-DD, got {value!r}")


def parse_ledger(text: str) -> Ledger:
    """Parse ledger YAML text."""
    try:
        raw = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as err:
        raise LedgerError(f"Invalid YAML: {err}") from err
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise LedgerError("Ledger must be a mapping")

    version = raw.get("version", LEDGER_VERSION)
    if version != LEDGER_VERSION:
        raise LedgerError(f"Unsupported ledger version {version}")

    settings = dict(DEFAULT_SETTINGS)
    raw_settings = raw.get("settings") or {}
    if not isinstance(raw_settings, dict):
        raise LedgerError("settings: expected a mapping")
    for key, value in raw_settings.items():
        if key not in DEFAULT_SETTINGS:
            raise LedgerError(f"settings: unknown setting '{key}'")
        settings[key] = _number(value, f"settings.{key}")

    investments: list[Investment] = []
    raw_investments = raw.get("investments") or []
    if not isinstance(raw_investments, list):
        raise LedgerError("investments: expected a list")
    for index, item in enumerate(raw_investments):
        where = f"investments[{index}]"
        if not isinstance(item, dict):
            raise LedgerError(f"{where}: expected a mapping")
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            raise LedgerError(f"{where}.label: required")
        investments.append(
            Investment(
                date=_parse_date(item.get("date"), f"{where}.date"),
                label=label.strip(),
                amount=_number(item.get("amount"), f"{where}.amount", allow_negative=True),
            )
        )

    fixed = _empty_fixed()
    for part in FIXED_PARTS:
        name = f"{part}_fixed"
        raw_fixed = raw.get(name) or []
        if not isinstance(raw_fixed, list):
            raise LedgerError(f"{name}: expected a list")
        for index, item in enumerate(raw_fixed):
            where = f"{name}[{index}]"
            if not isinstance(item, dict) or set(item) != {"from", "eur"}:
                raise LedgerError(f"{where}: expected 'from' and 'eur'")
            valid_from = str(item["from"])
            parse_month(valid_from)
            if any(p.valid_from == valid_from for p in fixed[part]):
                raise LedgerError(f"{where}: duplicate period starting {valid_from}")
            fixed[part].append(FixedPeriod(valid_from, _number(item["eur"], f"{where}.eur")))
        fixed[part].sort(key=lambda p: p.valid_from)

    months: dict[str, MonthEntry] = {}
    raw_months = raw.get("months") or {}
    if not isinstance(raw_months, dict):
        raise LedgerError("months: expected a mapping")
    for key, item in raw_months.items():
        key = str(key)
        parse_month(key)
        where = f"months.{key}"
        if item is None:
            continue
        if not isinstance(item, dict):
            raise LedgerError(f"{where}: expected a mapping")
        unknown = set(item) - {"bill", "feed_in", "energy", "note"}
        if unknown:
            raise LedgerError(f"{where}: unknown field(s) {', '.join(sorted(map(str, unknown)))}")
        note = item.get("note")
        entry = MonthEntry(
            bill=_section(item.get("bill"), BILL_FIELDS, f"{where}.bill"),
            feed_in=_section(item.get("feed_in"), FEED_IN_FIELDS, f"{where}.feed_in"),
            energy=_section(item.get("energy"), ENERGY_FIELDS, f"{where}.energy"),
            note=str(note) if note is not None else None,
        )
        if not entry.is_empty():
            months[key] = entry

    return Ledger(
        settings=settings,
        fixed=fixed,
        investments=investments,
        months=dict(sorted(months.items())),
    )


def _clean(values: dict[str, float], order: tuple[str, ...]) -> dict[str, float]:
    return {key: round(values[key], 4) for key in order if values.get(key) is not None}


def dump_ledger(ledger: Ledger) -> str:
    """Serialise a ledger to YAML text."""
    months: dict[str, Any] = {}
    for key in sorted(ledger.months):
        entry = ledger.months[key]
        item: dict[str, Any] = {}
        if entry.bill:
            item["bill"] = _clean(entry.bill, BILL_FIELDS)
        if entry.feed_in:
            item["feed_in"] = _clean(entry.feed_in, FEED_IN_FIELDS)
        if entry.energy:
            item["energy"] = _clean(entry.energy, ENERGY_FIELDS)
        if entry.note:
            item["note"] = entry.note
        if item:
            months[key] = item

    data = {
        "version": LEDGER_VERSION,
        "settings": {key: ledger.setting(key) for key in DEFAULT_SETTINGS},
        **{
            f"{part}_fixed": [
                {"from": p.valid_from, "eur": round(p.eur, 2)}
                for p in sorted(ledger.fixed.get(part, []), key=lambda p: p.valid_from)
            ]
            for part in FIXED_PARTS
        },
        "investments": [
            {"date": inv.date.isoformat(), "label": inv.label, "amount": round(inv.amount, 2)}
            for inv in sorted(ledger.investments, key=lambda inv: inv.date)
        ],
        "months": months,
    }
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return LEDGER_HEADER + body


# --------------------------------------------------------------------------
# Calculations
# --------------------------------------------------------------------------


@dataclass
class MonthEnergy:
    """Metered energy of one month (from Home Assistant statistics)."""

    production_kwh: float | None = None
    import_kwh: float | None = None
    export_kwh: float | None = None


@dataclass
class MonthResult:
    """Calculated figures of one month."""

    month: str
    complete: bool
    production_kwh: float | None = None
    import_kwh: float | None = None
    export_kwh: float | None = None
    self_consumption_kwh: float | None = None
    consumption_kwh: float | None = None
    bill_eur: float | None = None
    bill_variable_eur: float | None = None
    billed_kwh: float | None = None
    price_eur_kwh: float | None = None
    price_source: str | None = None
    feed_in_eur: float | None = None
    feed_in_estimated: bool = False
    benefit_eur: float | None = None
    net_cost_eur: float | None = None
    # --- calculation details (for the export) ---------------------------
    production_source: str | None = None  # statistics | ledger
    import_source: str | None = None  # statistics | ledger
    export_source: str | None = None  # statistics | ledger | feed_in
    fixed_eur: dict[str, float] = field(default_factory=dict)
    fixed_source: dict[str, str] = field(default_factory=dict)  # bill | period | none
    billed_kwh_source: str | None = None  # bill | metered
    price_basis_eur: float | None = None
    price_basis_kwh: float | None = None
    price_basis_months: list[str] = field(default_factory=list)
    feed_in_rate_eur_kwh: float | None = None
    cumulative_benefit_eur: float | None = None
    # bill / feed-in entries still to be made (complete months only)
    missing_fields: list[str] = field(default_factory=list)


@dataclass
class Summary:
    """Overall result of a calculation run."""

    months: list[MonthResult]
    investment_total_eur: float
    benefit_total_eur: float
    open_amount_eur: float
    payback_ratio: float | None
    avg_monthly_benefit_eur: float | None
    break_even: date | None
    self_sufficiency_12m: float | None
    self_consumption_ratio_12m: float | None
    last_complete: MonthResult | None
    current: MonthResult | None
    missing: list[str]
    # (month, cumulative benefit) for complete months, and the linear forecast
    # from the last complete month until break-even (empty if not applicable).
    cumulative: list[tuple[str, float]] = field(default_factory=list)
    projection: list[tuple[str, float]] = field(default_factory=list)
    # per fixed part: value valid this month, and all periods
    fixed_current_eur: dict[str, float] = field(default_factory=dict)
    fixed_periods: dict[str, list[tuple[str, float]]] = field(default_factory=dict)


def _sum(values: dict[str, float], *keys: str) -> float:
    return sum(values.get(key, 0.0) for key in keys)


def _pick(primary: float | None, fallback: float | None) -> float | None:
    return primary if primary is not None else fallback


def _missing_fields(entry: MonthEntry, *, feed_in_expected: bool) -> list[str]:
    """Return the bill and feed-in entries of a month that are still missing.

    Names are those of the set_month action. All amounts are required, and their
    kWh unless the amount is 0 (nothing billed).
    """
    missing = [] if "grid_eur" in entry.bill else ["grid_eur"]
    required = [(entry.bill, "", "supplier"), (entry.bill, "", "community")]
    if feed_in_expected:
        required += [(entry.feed_in, "feed_in_", "oemag"), (entry.feed_in, "feed_in_", "community")]
    for section, prefix, source in required:
        amount = section.get(f"{source}_eur")
        if amount is None:
            missing.append(f"{prefix}{source}_eur")
        if amount != 0 and f"{source}_kwh" not in section:
            missing.append(f"{prefix}{source}_kwh")
    return missing


def compute(
    ledger: Ledger,
    energy: dict[str, MonthEnergy],
    today: date,
) -> Summary:
    """Calculate all monthly and overall figures."""
    current_key = month_key(today)
    candidates = [key for key in ledger.months if key <= current_key]
    candidates += [month_key(inv.date) for inv in ledger.investments if month_key(inv.date) <= current_key]
    first_key = min(candidates) if candidates else current_key
    keys = month_range(first_key, current_key)

    min_import = ledger.setting("min_import_kwh_for_price")

    first_feed_in = min((key for key, entry in ledger.months.items() if entry.feed_in), default=None)

    results: list[MonthResult] = []
    # (variable EUR, billed kWh) per month for trailing averages
    price_basis: dict[str, tuple[float, float]] = {}
    feed_basis: dict[str, tuple[float, float]] = {}

    for key in keys:
        entry = ledger.months.get(key, MonthEntry())
        metered = energy.get(key, MonthEnergy())
        res = MonthResult(month=key, complete=key < current_key)

        for name in ("production", "import", "export"):
            stat, fallback = getattr(metered, f"{name}_kwh"), entry.energy.get(f"{name}_kwh")
            setattr(res, f"{name}_kwh", _pick(stat, fallback))
            source = "statistics" if stat is not None else "ledger" if fallback is not None else None
            setattr(res, f"{name}_source", source)
        if res.export_kwh is None and entry.feed_in:
            billed_export = _sum(entry.feed_in, "oemag_kwh", "community_kwh")
            if billed_export > 0:
                res.export_kwh, res.export_source = billed_export, "feed_in"
        if res.production_kwh is not None and res.export_kwh is not None:
            res.self_consumption_kwh = max(res.production_kwh - res.export_kwh, 0.0)
            if res.import_kwh is not None:
                res.consumption_kwh = res.import_kwh + res.self_consumption_kwh

        # --- bill & price -------------------------------------------------
        bill = entry.bill
        if any(k in bill for k in ("grid_eur", "supplier_eur", "community_eur")):
            res.bill_eur = _sum(bill, "grid_eur", "supplier_eur", "community_eur")
            for part in FIXED_PARTS:
                res.fixed_eur[part], res.fixed_source[part] = ledger.applied_fixed(part, key)
            res.bill_variable_eur = max(res.bill_eur - sum(res.fixed_eur.values()), 0.0)
            billed_kwh = _sum(bill, "supplier_kwh", "community_kwh")
            res.billed_kwh_source = "bill"
            if billed_kwh <= 0 and res.import_kwh:
                billed_kwh = res.import_kwh
                res.billed_kwh_source = "metered"
            res.billed_kwh = billed_kwh or None
            if billed_kwh > 0:
                price_basis[key] = (res.bill_variable_eur, billed_kwh)

        window = month_range(month_key(add_months(parse_month(key), -11)), key)
        if key in price_basis and price_basis[key][1] >= min_import:
            basis_months = [key]
            res.price_source = PRICE_MONTH
        else:
            basis_months = [k for k in window if k in price_basis]
            if not basis_months and key not in price_basis:
                # no bill yet: estimate from the 12 months before
                prev = month_range(month_key(add_months(parse_month(key), -12)), key)
                basis_months = [k for k in prev if k in price_basis]
            res.price_source = PRICE_TRAILING if key in price_basis else PRICE_ESTIMATE
        basis_eur = sum(price_basis[k][0] for k in basis_months)
        basis_kwh = sum(price_basis[k][1] for k in basis_months)
        if basis_kwh > 0:
            res.price_eur_kwh = basis_eur / basis_kwh
            res.price_basis_eur, res.price_basis_kwh = basis_eur, basis_kwh
            res.price_basis_months = basis_months
        else:
            res.price_source = None

        # --- feed-in ------------------------------------------------------
        feed = entry.feed_in
        if any(k in feed for k in ("oemag_eur", "community_eur")):
            res.feed_in_eur = _sum(feed, "oemag_eur", "community_eur")
            feed_kwh = _sum(feed, "oemag_kwh", "community_kwh") or (res.export_kwh or 0.0)
            if feed_kwh > 0:
                feed_basis[key] = (res.feed_in_eur, feed_kwh)
        elif res.export_kwh is not None:
            prev = month_range(month_key(add_months(parse_month(key), -12)), key)
            basis = [feed_basis[k] for k in prev if k in feed_basis]
            kwh = sum(b[1] for b in basis)
            if kwh > 0:
                res.feed_in_rate_eur_kwh = sum(b[0] for b in basis) / kwh
                res.feed_in_eur = res.export_kwh * res.feed_in_rate_eur_kwh
                res.feed_in_estimated = True

        if (
            res.self_consumption_kwh is not None
            and res.price_eur_kwh is not None
            and res.feed_in_eur is not None
        ):
            res.benefit_eur = res.self_consumption_kwh * res.price_eur_kwh + res.feed_in_eur
        if res.bill_eur is not None and res.feed_in_eur is not None and not res.feed_in_estimated:
            res.net_cost_eur = res.feed_in_eur - res.bill_eur

        if res.complete:
            res.missing_fields = _missing_fields(
                entry,
                feed_in_expected=bool(res.export_kwh or res.production_kwh)
                or (first_feed_in is not None and key >= first_feed_in),
            )

        results.append(res)

    complete = [r for r in results if r.complete]
    missing = [r.month for r in complete if r.benefit_eur is None]
    benefit_total = sum(r.benefit_eur or 0.0 for r in complete)
    investment_total = sum(inv.amount for inv in ledger.investments)
    open_amount = max(-investment_total - benefit_total, 0.0)
    payback = benefit_total / -investment_total if investment_total < 0 else None

    last12 = complete[-12:]
    with_benefit = [r.benefit_eur for r in last12 if r.benefit_eur is not None]
    avg = sum(with_benefit) / len(with_benefit) if with_benefit else None
    break_even: date | None = None
    if investment_total < 0:
        if open_amount <= 0:
            break_even = next(
                (parse_month(r.month) for r in _cumulative_crossing(complete, -investment_total)),
                None,
            )
        elif avg and avg > 0:
            needed = math.ceil(open_amount / avg)
            break_even = add_months(parse_month(current_key), needed - 1)

    cumulative: list[tuple[str, float]] = []
    running = 0.0
    for res in complete:
        running += res.benefit_eur or 0.0
        res.cumulative_benefit_eur = running
        cumulative.append((res.month, running))
    projection: list[tuple[str, float]] = []
    if cumulative and open_amount > 0 and avg and avg > 0 and break_even is not None:
        value, month = cumulative[-1][1], parse_month(cumulative[-1][0])
        projection.append((cumulative[-1][0], value))
        while month < break_even and len(projection) <= MAX_PROJECTION_MONTHS:
            month = add_months(month, 1)
            value = min(value + avg, -investment_total)
            projection.append((month_key(month), value))

    cons = [r for r in last12 if r.consumption_kwh is not None and r.import_kwh is not None]
    total_cons = sum(r.consumption_kwh or 0.0 for r in cons)
    self_sufficiency = 1 - sum(r.import_kwh or 0.0 for r in cons) / total_cons if total_cons > 0 else None
    prod = [r for r in last12 if r.self_consumption_kwh is not None and r.production_kwh]
    total_prod = sum(r.production_kwh or 0.0 for r in prod)
    self_ratio = sum(r.self_consumption_kwh or 0.0 for r in prod) / total_prod if total_prod > 0 else None

    return Summary(
        months=results,
        investment_total_eur=investment_total,
        benefit_total_eur=benefit_total,
        open_amount_eur=open_amount,
        payback_ratio=payback,
        avg_monthly_benefit_eur=avg,
        break_even=break_even,
        self_sufficiency_12m=self_sufficiency,
        self_consumption_ratio_12m=self_ratio,
        last_complete=complete[-1] if complete else None,
        current=results[-1] if results and not results[-1].complete else None,
        missing=missing,
        cumulative=cumulative,
        projection=projection,
        fixed_current_eur={part: ledger.fixed_for(part, current_key) for part in FIXED_PARTS},
        fixed_periods={
            part: [(p.valid_from, p.eur) for p in ledger.fixed.get(part, [])] for part in FIXED_PARTS
        },
    )


def _cumulative_crossing(months: list[MonthResult], target: float):
    total = 0.0
    for res in months:
        total += res.benefit_eur or 0.0
        if total >= target:
            yield res
            return


# --------------------------------------------------------------------------
# Export of the detailed calculation
# --------------------------------------------------------------------------

EXPORT_COLUMNS: tuple[str, ...] = (
    "month",
    "complete",
    "bill_grid_eur",
    "bill_supplier_eur",
    "bill_community_eur",
    "bill_total_eur",
    "grid_fixed_eur",
    "grid_fixed_source",
    "supplier_fixed_eur",
    "supplier_fixed_source",
    "bill_variable_eur",
    "billed_supplier_kwh",
    "billed_community_kwh",
    "billed_kwh",
    "billed_kwh_source",
    "price_own_month_eur_kwh",
    "price_eur_kwh",
    "price_source",
    "price_basis_eur",
    "price_basis_kwh",
    "price_basis_months",
    "stat_production_kwh",
    "ledger_production_kwh",
    "production_kwh",
    "production_source",
    "stat_import_kwh",
    "ledger_import_kwh",
    "import_kwh",
    "import_source",
    "stat_export_kwh",
    "ledger_export_kwh",
    "feed_in_billed_kwh",
    "export_kwh",
    "export_source",
    "self_consumption_kwh",
    "consumption_kwh",
    "feed_in_oemag_eur",
    "feed_in_oemag_kwh",
    "feed_in_community_eur",
    "feed_in_community_kwh",
    "feed_in_eur",
    "feed_in_estimated",
    "feed_in_rate_eur_kwh",
    "benefit_self_consumption_eur",
    "benefit_eur",
    "cumulative_benefit_eur",
    "net_cost_eur",
    "note",
    "missing_fields",
)


def export_rows(ledger: Ledger, energy: dict[str, MonthEnergy], summary: Summary) -> list[dict[str, Any]]:
    """Return one row per month with all inputs, intermediate steps and results."""
    rows: list[dict[str, Any]] = []
    for res in summary.months:
        entry = ledger.months.get(res.month, MonthEntry())
        metered = energy.get(res.month, MonthEnergy())
        bill, feed = entry.bill, entry.feed_in
        own_price = None
        if res.bill_variable_eur is not None and res.billed_kwh:
            own_price = res.bill_variable_eur / res.billed_kwh
        self_part = None
        if res.self_consumption_kwh is not None and res.price_eur_kwh is not None:
            self_part = res.self_consumption_kwh * res.price_eur_kwh
        billed_feed_kwh = _sum(feed, "oemag_kwh", "community_kwh") if feed else None
        rows.append(
            {
                "month": res.month,
                "complete": res.complete,
                "bill_grid_eur": bill.get("grid_eur"),
                "bill_supplier_eur": bill.get("supplier_eur"),
                "bill_community_eur": bill.get("community_eur"),
                "bill_total_eur": res.bill_eur,
                "grid_fixed_eur": res.fixed_eur.get("grid"),
                "grid_fixed_source": res.fixed_source.get("grid"),
                "supplier_fixed_eur": res.fixed_eur.get("supplier"),
                "supplier_fixed_source": res.fixed_source.get("supplier"),
                "bill_variable_eur": res.bill_variable_eur,
                "billed_supplier_kwh": bill.get("supplier_kwh"),
                "billed_community_kwh": bill.get("community_kwh"),
                "billed_kwh": res.billed_kwh,
                "billed_kwh_source": res.billed_kwh_source,
                "price_own_month_eur_kwh": own_price,
                "price_eur_kwh": res.price_eur_kwh,
                "price_source": res.price_source,
                "price_basis_eur": res.price_basis_eur,
                "price_basis_kwh": res.price_basis_kwh,
                "price_basis_months": " ".join(res.price_basis_months),
                "stat_production_kwh": metered.production_kwh,
                "ledger_production_kwh": entry.energy.get("production_kwh"),
                "production_kwh": res.production_kwh,
                "production_source": res.production_source,
                "stat_import_kwh": metered.import_kwh,
                "ledger_import_kwh": entry.energy.get("import_kwh"),
                "import_kwh": res.import_kwh,
                "import_source": res.import_source,
                "stat_export_kwh": metered.export_kwh,
                "ledger_export_kwh": entry.energy.get("export_kwh"),
                "feed_in_billed_kwh": billed_feed_kwh,
                "export_kwh": res.export_kwh,
                "export_source": res.export_source,
                "self_consumption_kwh": res.self_consumption_kwh,
                "consumption_kwh": res.consumption_kwh,
                "feed_in_oemag_eur": feed.get("oemag_eur"),
                "feed_in_oemag_kwh": feed.get("oemag_kwh"),
                "feed_in_community_eur": feed.get("community_eur"),
                "feed_in_community_kwh": feed.get("community_kwh"),
                "feed_in_eur": res.feed_in_eur,
                "feed_in_estimated": res.feed_in_estimated,
                "feed_in_rate_eur_kwh": res.feed_in_rate_eur_kwh,
                "benefit_self_consumption_eur": self_part,
                "benefit_eur": res.benefit_eur,
                "cumulative_benefit_eur": res.cumulative_benefit_eur,
                "net_cost_eur": res.net_cost_eur,
                "note": entry.note,
                "missing_fields": " ".join(res.missing_fields),
            }
        )
    return rows


def export_csv(rows: list[dict[str, Any]]) -> str:
    """Render export rows as CSV (comma separated, dot decimals)."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                key: (round(value, 6) if isinstance(value, float) else "" if value is None else value)
                for key, value in row.items()
            }
        )
    return buffer.getvalue()
