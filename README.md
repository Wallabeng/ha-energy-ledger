# Energy Ledger for Home Assistant

A custom integration that replaces an "electricity & PV payback" spreadsheet with
Home Assistant. It keeps a **monthly ledger** of electricity bills, feed-in
compensation and PV investments in a readable YAML file, combines it with the
**metered energy** from your inverter / smart meter (e.g. Fronius), and computes:

* the **actually paid price** per kWh of every month,
* the monthly and cumulative **PV benefit** (self-consumption × paid price + feed-in),
* **payback** progress, open amount and the projected **break-even** date,
* **self-sufficiency** and **self-consumption ratio** (last 12 months).

Bills are entered **in Home Assistant**, through a small form on a dashboard
or via actions.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → *Custom repositories* → add `https://github.com/Wallabeng/ha-energy-ledger`,
   type *Integration*. (The repository must be public for HACS.)
2. Install **Energy Ledger**, restart Home Assistant.

### Manual

Copy `custom_components/energy_ledger` into `/config/custom_components/` and restart.

## Setup

*Settings → Devices & services → Add integration → Energy Ledger*

| Field | Meaning |
|---|---|
| Ledger file | YAML file relative to `/config` (default `energy_ledger.yaml`). Created if missing. |
| PV production energy | total-increasing energy sensor of the inverter (Fronius: *Energy total*) |
| Grid import energy | energy imported from the grid (Fronius Smart Meter: *Energy real consumed*) |
| Grid export energy | energy exported to the grid (Fronius Smart Meter: *Energy real produced*) |

The sensors can be changed later via *Configure*. Monthly kWh are read from the
sensors' **long-term statistics**, so history recorded before the integration
was installed is used as well.

## How the numbers are calculated

For every month:

```
bill            = grid_eur + supplier_eur + community_eur
variable part   = bill − fixed grid part − fixed supplier part
                  (each: the bill's own *_fixed_eur if given, else the period value)
paid price      = variable part / (supplier_kwh + community_kwh)
self-consumed   = production − export            (from statistics; ledger "energy" as fallback)
feed-in         = feed_in.oemag_eur + feed_in.community_eur
benefit         = self-consumed × paid price + feed-in
net cost        = feed-in − bill
```

* Fixed fees of the grid operator and of the supplier (base fee, meter fee, …)
  are excluded from the price because PV self-consumption does not avoid them.
  They change over time, so they are kept as **periods** (`grid_fixed`,
  `supplier_fixed`, each valid from a month until the next period).
  A bill's own `grid_fixed_eur` / `supplier_fixed_eur` overrides the period for
  that month only — leave these empty unless a bill is an exception (tariff change
  within the month, correction bill, one-off fixed charge). They are not part of the
  entry form; set them with `energy_ledger.set_month` or in the file.
* Months with less billed import than `min_import_kwh_for_price` (default 50 kWh)
  use the **trailing 12-month** weighted price, because the per-kWh price of tiny
  volumes is meaningless.
* Months without a bill yet (e.g. the current month) use an **estimate** from the
  previous 12 months; missing feed-in statements are estimated from the
  trailing feed-in rate. Sensor attributes show `price_source`
  (`month` / `trailing` / `estimate`) and `feed_in_estimated`.
* Break-even = open amount ÷ average monthly benefit of the last 12 complete months.

## Ledger file

See [`examples/energy_ledger.example.yaml`](examples/energy_ledger.example.yaml).

```yaml
version: 1
settings:
  min_import_kwh_for_price: 50.0
grid_fixed:                     # fixed grid part per month, valid from a month on
- {from: 2024-01, eur: 9.5}
- {from: 2025-01, eur: 10.8}
supplier_fixed:                 # supplier base fee per month, valid from a month on
- {from: 2024-01, eur: 3.9}
investments:
- {date: '2024-04-15', label: PV system, amount: -11000.0}   # negative = expense
- {date: '2024-06-30', label: Subsidy, amount: 2000.0}       # positive = subsidy
months:
  2024-07:
    bill:    {grid_eur: 18.2, grid_fixed_eur: 9.5, supplier_eur: 15.3, community_eur: 2.1,
              supplier_kwh: 61.0, community_kwh: 18.5}
    feed_in: {oemag_eur: 30.1, oemag_kwh: 520.0, community_eur: 6.4, community_kwh: 80.0}
    energy:  {production_kwh: 1210.0}   # optional fallback when statistics are missing
    note: free text
```

You can edit the file by hand and then run the `energy_ledger.reload` action.
Comments are **not** preserved when Home Assistant writes the file.

## Entering data

**Form entities** (for a dashboard): `select …_form_month`, nine `number` fields
(bill and feed-in) and `button …_form_save_bill`. Selecting a month loads its
stored values; pressing *save* replaces that month's bill and feed-in sections
(energy fallback, note and `*_fixed_eur` overrides are kept).

Past months with missing entries are marked in the selector (`2024-02 ⚠️`; the marker is
part of the option and state). Attributes: `month` (without marker), `missing_fields`
(selected month), `incomplete_months` and `grid_fixed_eur` / `supplier_fixed_eur` (applied
to the selected month: the bill's own value, else the period value). All form fields are required, including those of
the energy community; the feed-in fields only once there is PV production or feed-in.
Enter `0` EUR where nothing was billed; the kWh may then stay empty.

**Actions**

| Action | Purpose |
|---|---|
| `energy_ledger.set_month` | create/update a month; only given fields change (`grid_eur`, …, `feed_in_oemag_eur`, …, `production_kwh`, `note`) |
| `energy_ledger.delete_month` | remove a month |
| `energy_ledger.add_investment` | add an investment (negative) or subsidy (positive) |
| `energy_ledger.remove_investment` | remove investments by label |
| `energy_ledger.set_grid_fixed` / `set_supplier_fixed` | set the fixed grid / supplier part (EUR/month) valid from a month on (`valid_from`, `amount`); replaces a period with the same start |
| `energy_ledger.remove_grid_fixed` / `remove_supplier_fixed` | remove the period starting in `valid_from` |
| `energy_ledger.export_calculation` | write the detailed calculation as CSV (see below); returns a summary |
| `energy_ledger.reload` | re-read the file after manual edits |

## Entities

| Sensor | |
|---|---|
| Paid price last month | EUR/kWh, attributes `month`, `price_source` |
| PV benefit last month / this month (estimate) | EUR |
| Net electricity cost last month | feed-in − bill |
| PV benefit total | EUR; attributes `missing_months`, `cumulative`, `projection` (chart data) |
| Net investment, Open amount, Payback (%), Average monthly benefit, Break-even (date) | |
| Fixed grid part (current), Fixed supplier part (current) | EUR/month valid this month; attribute `periods` |
| Self-sufficiency, Self-consumption ratio | last 12 complete months |

## Checking the calculation (export)

Press **Export calculation** (diagnostic button) or run `energy_ledger.export_calculation`
(optional `file_name`, default `energy_ledger_export.csv`; `include_rows: true` also
returns all rows in the action response, e.g. for use over the REST API). The CSV in `/config`
has one row per month with every input, its source and each intermediate step:

* `missing_fields`: bill and feed-in entries still to be made,
* bill parts, fixed grid/supplier part applied and their source (`bill` / `period` / `none`),
  variable part, billed kWh,
* the month's own price, the price used, `price_source` and the basis
  (EUR, kWh and months of the trailing average),
* production / import / export from **statistics** and from the **ledger** side by side,
  the value used and its source,
* self-consumption, consumption, feed-in (and the rate used when estimated),
* benefit split into the self-consumption part and feed-in, cumulative benefit, net cost.

## Statistics

Monthly long-term statistics are published for charts (`statistics-graph`,
period *month*):

| Statistic id | Unit | Type |
|---|---|---|
| `energy_ledger:benefit` | EUR | sum |
| `energy_ledger:bill` | EUR | sum |
| `energy_ledger:feed_in` | EUR | sum |
| `energy_ledger:net_cost` | EUR | sum |
| `energy_ledger:self_consumption` | kWh | sum |
| `energy_ledger:price` | EUR/kWh | mean |

## Dashboard

[`examples/dashboard.yaml`](examples/dashboard.yaml) contains a two-view dashboard
(overview + maintenance form). The amortisation chart needs
[apexcharts-card](https://github.com/RomRider/apexcharts-card) from HACS.

## Development

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt ruff
ruff check . && ruff format --check .
pytest
```

CI runs hassfest, the HACS validation (public repositories only) and the tests.

## License

[MIT](LICENSE)
