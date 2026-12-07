# Demo Tea Shop HR & Payroll System

[繁體中文](README.zh-TW.md)

A single-machine web app built for one beverage shop. It turns POS punch records and shift schedules into attendance, overtime, Taiwan labor/health insurance and pension contributions, and a monthly payroll.

> All shop, employee and brand data in this repository is demo data (brand: 「示範茶飲」).

![Payroll register](docs/screenshots/payroll.png)

**Flow:** Punches & shifts → attendance reconciliation → monthly payroll

## Author contributions and AI collaboration

- **Author:** Harvey Lo ([HarveyLo679](https://github.com/HarveyLo679)).
- **Development method:** AI-assisted development. The code was written with AI coding agents under the author's direction.
- **Author's work:** the author set the requirements based on the existing payroll workbook and payroll rules, reviewed the results, and decided which changes to accept.
- **Test baselines:** test expectations come from values already calculated in the original workbook and from published formulas (see `tests/`).

## Background and motivation

The system was built for one beverage shop, to streamline its monthly payroll calculation. The shop's payroll used to live in an Excel workbook built on cross-sheet lookups; the system moves the same reference data (insurance bracket tables, leave types, bonus tiers, salary base) into a local SQLite database and recalculates each month from punches, shifts, leave and adjustment records. Many calculation details follow that shop's own rules, so it is not a general-purpose payroll system for every shop. The shop currently uses this system for its monthly payroll.

`seed/extract.py` reads the reference tables from the source workbook into JSON files under `seed/data/`.
Records are linked by employee code instead of employee name. All data stays on the local machine, and the server listens only on `127.0.0.1`.

## Features

- **Employees**: full-time (monthly) and hourly staff, health-insurance dependants, annual leave entitlements, salary change history, and schedule nicknames used to match imported schedules.
- **Monthly period**: create a period, import the POS punch CSV (UTF-8 or Big5), then lock the period after payday.
- **Shift schedule**: an employee × date grid with click and drag editing, configurable shift templates, and Excel import/export. Each cell records whether it was imported or entered by hand.
- **Attendance and overtime**: rebuilt from punches and shifts, with rounding to a configurable unit, a late-arrival threshold, a closing-shift grace window, split shifts, break rules, and per-minute pay for staff who do not punch breaks. Manual edits are kept on rebuild, and every row can be reset.
- **Day types**: weekday, rest day, regular day off, national holiday, typhoon day and shop closure. Rest days and days off are assigned only through the holiday settings, not inferred from weekends.
- **Leave, mileage and adjustments**: leave deductions, statutory annual leave, mileage and other additions or deductions.
- **Bonuses**: supervisor scores and bonus tiers from the settings.
- **Insurance and pension**: labor insurance, employment insurance, occupational accident insurance, health insurance, labor pension, and the wage arrears fund. Coverage days use a 30-day month. Each component is rounded separately, and the mild-disability premium subsidy is supported.
- **Supplementary health premium**: the system shows an estimate, and the actual amount is entered by hand.
- **Payroll outputs**: payroll register, payslips, bank transfer list and insurance detail. The payroll register flags rows whose employee data changed after the last run.
- **Excel exports**: payroll, transfer list, insurance detail, attendance, and a yearly workbook for the accountant.
- **Settings**: yearly rate sets and bracket tables (create a year by copying the previous one, then paste the new tables), leave types, bonus rules, salary base, attendance policy, holidays, and backup.

## Tech stack

| Layer | Technology |
|---|---|
| Language | Python 3.11+ |
| Web | FastAPI, Uvicorn, Jinja2 templates, python-multipart |
| Session | Starlette `SessionMiddleware` (itsdangerous), used for flash messages |
| Data | SQLAlchemy 2, SQLite (WAL mode) |
| Excel | openpyxl |
| Front end | Server-rendered HTML, plain JavaScript and CSS |
| Tests | pytest |

## Architecture

```mermaid
flowchart LR
    B[Browser] --> R["FastAPI routers<br/>core / people / month / payroll"]
    R --> S["services<br/>attendance · shifts · leave · insurance<br/>bonus · payroll · policy · excel_export"]
    S --> M[SQLAlchemy models]
    M --> D[(SQLite<br/>data/erp.db)]
    J["seed/data/*.json<br/>brackets · leave types · bonus rules"] --> SD[app.seed] --> D
    X[Source workbook .xlsx] --> E[seed/extract.py] --> J
```

- **Calculations live in `app/services/`**. The routers handle forms, redirects and templates. `insurance.py` is the only module that calculates premiums.
- **Money uses `Decimal` with `ROUND_HALF_UP`**, because Python's built-in `round` uses banker's rounding. Overtime multipliers come from a table keyed by day type.
- **Attendance is derived data.** Rebuilding it from punches and the shift grid keeps fields that were edited by hand.
- **The payroll register is a snapshot.** Payroll that has already been run does not change silently when employee settings change. `stale_check` lists the rows that need a re-run.
- **Rate sets are per year.** A new period uses the rate set for its year, or falls back to the latest one and shows a warning.
- **Personal data is kept out of version control.** `.gitignore` excludes `data/`, `seed/data/employees.json`, workbooks and punch CSV files. Backups use the sqlite3 backup API, so changes still in the WAL file are included.

## Getting started

Requirements: Python 3.11 or later.

To try the demo in a fresh checkout, copy the demo employee roster into the employee seed file:

```bash
cp seed/data/employees.example.json seed/data/employees.json
```

**Start scripts:** on macOS run `啟動系統.command`, and on Windows run `啟動系統.bat`. The first run creates `.venv`, installs `requirements.txt`, seeds the database if `data/erp.db` does not exist, and opens the browser at <http://127.0.0.1:8760>.

**Manual start:**

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.seed --employees && python -m app.main
```

### Run the ten-person demo

After installing the dependencies, run:

```bash
python -m app.demo
```

Open <http://127.0.0.1:8761>. The demo builds a temporary database with four full-time staff and six hourly staff for November 2026. The sample month includes split shifts, overtime, leave, bonuses and payroll adjustments. **月結與薪資** (Monthly payroll) opens the underlying records and payroll register, where you can export the results to Excel. The temporary database is removed when the demo stops.

To try the imports by hand in a fresh checkout, load the [demo employees](seed/data/employees.example.json) as described above, create the **November 2026** period, then upload the [demo schedule](seed/demo/shifts-2026-11.csv) and [demo POS punches](seed/demo/punches-2026-11.csv). Select **重新試算薪資清冊** (Recalculate payroll) to generate the register.

### Run the tests

The tests use a temporary database. The payroll workflow tests supply synthetic punches and attendance as part of their setup.

```bash
python -m pytest tests -q
```

## Screenshots

These screenshots show the ten-person demo for November 2026.

| | |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Monthly period](docs/screenshots/period.png) |
| Dashboard: headcount, monthly payroll totals, workflow steps | Monthly period page |
| ![Attendance and overtime](docs/screenshots/attendance.png) | ![Insurance detail](docs/screenshots/insurance.png) |
| Attendance and overtime table | Labor and occupational accident insurance detail |
