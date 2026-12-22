# CLAUDE.md - ha-energy-ledger

Home Assistant custom integration (`energy_ledger`) that replaces an electricity/PV
payback spreadsheet: a YAML ledger of bills, feed-in and investments, combined with
metered energy from long-term statistics. Installed via HACS (custom repository).

## Layout

```
custom_components/energy_ledger/
  ledger.py        # PURE PYTHON: model, YAML parse/dump, all calculations (no HA imports)
  coordinator.py   # DataUpdateCoordinator: ledger file IO, reads recorder statistics,
                   # publishes external statistics energy_ledger:*
  __init__.py      # setup, FormState (shared form values), actions (services)
  config_flow.py   # user step (file + 3 energy sensors) and options flow (sensors)
  sensor.py        # calculated figures (value_fn over ledger.Summary)
  select.py / number.py / button.py   # "enter bill" form entities
  const.py, entity.py, services.yaml, strings.json, translations/{en,de}.json
examples/          # dashboard.yaml (sections view, apexcharts-card), example ledger
tests/             # test_ledger.py (pure), test_init.py (HA + recorder)
```

## Conventions

- Business logic goes into `ledger.py` and is unit-tested there; HA files stay thin.
- Ledger fields are defined once in `ledger.py` (`BILL_FIELDS`, `FEED_IN_FIELDS`,
  `ENERGY_FIELDS`); `const.FORM_FIELDS` is the subset shown in the entry form (without the
  per-bill `*_fixed_eur` overrides, which only `set_month` and the file offer). Keep services.yaml and translations in sync.
- `strings.json` and `translations/*.json` are generated together (English + German);
  when changing names, update all three files.
- Never commit a real ledger (contains private financial data); `.gitignore` excludes
  `energy_ledger.yaml`. Examples use made-up numbers.
- Ledger schema: `settings`, `grid_fixed` / `supplier_fixed` (periods `{from: YYYY-MM, eur}`,
  generic via `ledger.FIXED_PARTS`; actions `set_/remove_<part>_fixed` are registered per part),
  `investments`, `months`. Document schema changes in README.md and `LEDGER_HEADER` in ledger.py.
- Every intermediate step of `compute()` is stored on `MonthResult` and exported by
  `export_rows()` / `export_csv()` (`EXPORT_COLUMNS`); keep the export in sync when the
  calculation changes.
- Recorder API in use: `StatisticMetaData` with `mean_type` + `unit_class` (no `has_mean`).

## Commands

```bash
pip install -r requirements_test.txt ruff   # Python 3.13
ruff check . && ruff format --check .
pytest -q
```

CI (`.github/workflows/validate.yaml`): hassfest, HACS action, ruff + pytest.

## Keeping docs up to date

After structural changes (files, entities, actions, ledger schema, statistics),
update README.md and this file.
