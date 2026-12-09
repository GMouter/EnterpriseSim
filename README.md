# EnterpriseSim - company, economics and manufacturing planning

EnterpriseSim models Meridian Industrial Systems Ltd and currently simulates
synthetic economic conditions, customer demand, pricing, quotations, sales
orders and order backlog. It also provides a synthetic 2021 opening inventory
subledger and isolated inventory movement services. The current simulation
does not execute production, fulfilment, dispatch, recognised revenue or
operational accounting.

## Requirements and setup

Python 3.11 or newer. From the project directory, on Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
```

Use an installed Python version of at least 3.11 if 3.11 is unavailable.
SQLite is the default and needs no server. To use PostgreSQL, install
`python -m pip install -e ".[test,postgres]"` and set
`ENTERPRISESIM_DATABASE_URL` to a SQLAlchemy `postgresql+psycopg://...` URL.
Database creation and credentials are the operator's responsibility.
PostgreSQL compatibility is designed for but has not been integration-tested.

## Initialise, seed and report

```powershell
enterprisesim init-db
enterprisesim seed
enterprisesim seed
enterprisesim trial-balance
enterprisesim trial-balance --as-of 2021-01-01
enterprisesim opening-balance-sheet
python -m pytest
```

Tests are classified with pytest markers. The default command above still runs
the complete suite. Run categories independently when developing:

```powershell
python -m pytest -m unit
python -m pytest -m integration
python -m pytest -m scenario
python -m pytest --durations=20
```

Database-backed tests use disposable per-test SQLite files copied from
schema, opening-balance, or immutable scenario templates with SQLite's backup
API. Expensive scenario inputs are generated once per module where safe, then
copied before each test; no test shares writable database state. Tests that
require distinct generated inputs still create those scenarios explicitly.

For a reproducible targeted performance comparison, run the following in
PowerShell before and after a change, using different report paths. Timings
cover test execution only, not fixture setup. The plugin fingerprints the
isolated test databases; it excludes only Alembic's version table. Set
`PERF3_INSTRUMENT` to collect SQL counts, cursor time, flush counts and selected
Python call counts. Instrumented timings are not comparable to uninstrumented
timings.

```powershell
$env:PERF3_REPORT = "$env:TEMP\perf3-wall.json"
Remove-Item Env:PERF3_INSTRUMENT -ErrorAction SilentlyContinue
python -m pytest -q -p benchmarks.perf3_profile `
  tests\test_pricing.py::test_run_reproducibility_isolation_and_ledger `
  tests\test_commercial_events.py::test_insolvency_restricts_credit_and_comparison_preserves_ledgers `
  tests\test_mrp.py::test_execution_run_generation_and_empty_stock_release_are_idempotent
$env:PERF3_REPORT = "$env:TEMP\perf3-instrumented.json"
$env:PERF3_INSTRUMENT = "1"
python -m pytest -q -p benchmarks.perf3_profile `
  tests\test_pricing.py::test_run_reproducibility_isolation_and_ledger `
  tests\test_commercial_events.py::test_insolvency_restricts_credit_and_comparison_preserves_ledgers `
  tests\test_mrp.py::test_execution_run_generation_and_empty_stock_release_are_idempotent
Remove-Item Env:PERF3_INSTRUMENT, Env:PERF3_REPORT
```

To retain isolated scenario databases for comparing derived reports, set
`PERF3_SAVE_DIR` to an existing temporary directory before the test run. For
example, the MRP copy can be fingerprinted with:

```powershell
python benchmarks\perf3_reports.py `
  "$env:TEMP\test_execution_run_generation_and_empty_stock_release_are_idempotent.db" `
  mrp "$env:TEMP\perf3-mrp-reports.json"
```

The script also accepts `events` for the event-comparison database. These
copies and JSON reports are temporary and should not be committed.

The default database is `enterprisesim.db` in the current directory. The first
command upgrades it to the latest Alembic revision. Seed is repeatable and
rejects conflicting existing data rather than replacing it. The CLI must be
run after initialisation; report commands require a seeded company.
The opening report shows the opening journal specifically; the trial balance
includes all journals up to the optional inclusive date.

Expected opening totals: assets GBP 52,000,000; liabilities GBP 32,000,000;
equity GBP 20,000,000. The trial balance has debits and credits of
GBP 52,000,000 each. All amounts are pounds, not millions.

The `--database-url` and `--config` global options precede the command.
Alternatively set `ENTERPRISESIM_DATABASE_URL` and `ENTERPRISESIM_CONFIG`;
see [.env.example](.env.example). The example is not automatically loaded.
The built-in [company configuration](src/enterprisesim/data/company.json)
is validated with Pydantic. It specifies the seed, which future simulation
modules must explicitly pass to their own random generators; Phase 1 does not
generate random activity. The default seed is 42, an implementation choice
because none was specified. Changes to opening data after seeding are rejected.
Existing databases must be migrated when the schema changes.
The CLI requires a persistent database; in-memory SQLite cannot be shared
between its separate invocations.

See [architecture](docs/architecture.md), [schema](docs/schema.md) and
[accounting assumptions](docs/accounting.md) for boundaries and limitations.

## Economic environment

After `init-db`, the following commands validate configuration and create
independent, named, reproducible runs. Names must not already exist:

```powershell
enterprisesim validate-economics
enterprisesim list-scenarios
enterprisesim simulate-economics --scenario baseline --run my-baseline --seed 42
enterprisesim simulate-economics --scenario severe_recession --run my-recession --seed 42
enterprisesim simulate-economics --scenario energy_crisis --run my-energy --seed 42
enterprisesim compare-economics --baseline my-baseline --run my-recession
enterprisesim compare-economics --baseline my-baseline --run my-energy
enterprisesim export-economics --run my-baseline --output baseline.csv
enterprisesim diagnose-economics --run my-baseline
enterprisesim import-economics examples\economic_history_synthetic_fixture.csv --run sample-history --missing omit
```

The fixture is synthetic, not historical data. Custom model/scenario JSON may be
specified with `--economic-config` on the validation, listing and simulation
commands. Read [economic model and data guide](docs/economics.md) for equations,
units, point-in-time import semantics, limitations and the Python API.

## Manufacturing planning data

See [manufacturing planning masters](docs/manufacturing.md) and
[opening subledger design](docs/subledger-design.md). The optional master seed
adds fictional products, materials, customers, suppliers and workforce plans
without changing the original accounting journal.

The preliminary [feasibility audit](docs/feasibility-audit.md) and
[opening receivables](docs/opening-receivables.md) can be run with:

```powershell
enterprisesim init-db
enterprisesim manufacturing-feasibility
enterprisesim seed-opening-receivables
enterprisesim reconcile-opening-receivables
```

These are preliminary manufacturing and receivables foundations.

For non-activating manufacturing design and receivables-health comparisons, see
[manufacturing remediation](docs/manufacturing-remediation.md).

Select the hybrid design explicitly with `enterprisesim activate-manufacturing`
after seeding manufacturing. Use `enterprisesim active-manufacturing-report`
and `enterprisesim standard-cost --sku SKU-001` for its feasibility, payroll
and synthetic cost assumptions. See [active manufacturing](docs/active-manufacturing.md)
for versioning, original-reference reports and limitations.

Customer purchase-request planning is described in
[customer demand](docs/customer-demand.md). Requests are not sales orders or
accounting transactions.

The separate [indicative pricing engine](docs/pricing.md) prices existing
requests without converting them into quotations, orders or revenue.

The separate [quotation and conversion model](docs/quotations.md) simulates
customer responses to proposed prices without creating orders or revenue.

The separate [sales order and backlog foundation](docs/sales-orders.md)
snapshots accepted quotations into unfulfilled orders, reports dated backlog
and gross indicative manufacturing-resource exposure, and does not create
revenue, fulfilment or accounting activity.

The separate [credit control foundation](docs/credit-control.md) evaluates
run-scoped credit decisions against explicitly synthetic, dated exposure
snapshots. Approved orders reserve credit capacity within that credit run;
the model does not simulate payments, invoicing, or recognised revenue.

The [commercial events and customer dynamics](docs/commercial-events.md)
module adds immutable, run-scoped commercial events and dated customer state
projections. It can change future demand, quotation acceptance probabilities,
and credit decisions without rewriting the shared customer master or completed
runs. See the guide for event assumptions, explicit injection, stochastic
generation, and matched-scenario reporting.

The [inventory foundation](docs/inventory.md) adds logical warehouses and
locations, item-level inventory masters, a synthetic opening subledger dated
1 January 2021, legacy WIP batches, weighted-average movement services,
reservations and as-of reports. Opening stock is not available to 2026
commercial runs; no intervening procurement/production history, production
execution, fulfilment or inventory journals are simulated.

The [procurement foundation](docs/procurement.md) adds versioned synthetic
supplier-material profiles, economic-index-adjusted price snapshots,
run-scoped requisitions and purchase orders, deterministic delivery and quality
outcomes, and atomic receipts into isolated operational inventory runs. It
does not reuse 2021 opening stock for 2026 or create supplier invoices,
accounts payable, cash flows, or accounting journals.

The [MRP planning foundation](docs/mrp.md) creates dated, run-scoped material
requirements from credit-approved sales orders, nets available stock and
dated procurement supply, and can release material proposals as procurement
requisitions. Its production quantities and hours are indicative plans only:
it does not execute production, consume stock, reserve capacity, or create
accounting entries. MRP cost reporting extends frozen per-unit standard cost
by outstanding quantity and distinguishes inventory carrying value from
incremental planned manufacturing cost.

The separate [finite-capacity scheduling foundation](docs/scheduling.md)
projects MRP production batches through deterministic hourly machine and
facility-labour calendars. It supports policy and capacity comparisons,
material-readiness flags, schedule validation and CSV exports. Schedules are
planning-only and do not authorize production, reserve materials, create
inventory, recognize revenue, or post journals.

The independent validator reconciles persisted batches and routing to the
source MRP and checks capacity, calendar and downtime constraints. Reports
include SKU and customer-order delivery breakdowns, monthly setup/processing
workload and outsourced lead-time ranges. Material readiness remains an MRP
aggregate indicator, not batch-level proof of physical material availability.
For the matched A/B/C, sequencing-policy, capacity-sensitivity and later
procurement demonstration, see [scheduling](docs/scheduling.md).

The [production-order release foundation](docs/production-execution.md)
creates execution-run orders from scheduled batches, freezes batch BOM/routing
inputs, and requires date-eligible commercial approval plus available physical
materials before atomically reserving stock. Release does not execute
production, consume inventory, or post journals. Separate execution runs use
separate compatible inventory branches; expired schedule dates require
replanning rather than backdated release.

After initializing and seeding the company, manufacturing and inventory
masters, then create a 2026 economic run and the matched Q1 policy comparison.
The inventory seeding step creates the canonical 2021 opening ledger but the
procurement demo creates separate empty inventory branches and never assumes
that opening stock survived to 2026.

```powershell
enterprisesim init-db
enterprisesim seed
enterprisesim seed-manufacturing
enterprisesim activate-manufacturing --design hybrid
enterprisesim seed-opening-inventory
enterprisesim validate-procurement-config
enterprisesim seed-supplier-profiles
enterprisesim simulate-economics --scenario baseline --run procurement-economics --seed 3502026
enterprisesim run-procurement-demo --economic-run procurement-economics --run-prefix procurement-q1
enterprisesim compare-procurement-strategies --runs procurement-q1-cost-focused procurement-q1-balanced procurement-q1-resilience-focused --as-of 2026-03-31
enterprisesim procurement-report --run procurement-q1-balanced --as-of 2026-03-31
enterprisesim export-procurement --run procurement-q1-balanced --as-of 2026-03-31 --output procurement-q1.csv
```

Procurement setup requires company and supplier/material masters, an activated
manufacturing configuration, and an initialized inventory master. See
[procurement assumptions and commands](docs/procurement.md) for all lifecycle
commands, point-in-time pricing rules, and interpretation limits.

After seeding company and manufacturing masters and explicitly activating a
manufacturing revision, reproduce the opening inventory subledger and reports:

```powershell
.\.venv\Scripts\python.exe -m enterprisesim.cli init-db
.\.venv\Scripts\python.exe -m enterprisesim.cli seed
.\.venv\Scripts\python.exe -m enterprisesim.cli seed-manufacturing
.\.venv\Scripts\python.exe -m enterprisesim.cli activate-manufacturing --design hybrid
.\.venv\Scripts\python.exe -m enterprisesim.cli seed-opening-inventory
.\.venv\Scripts\python.exe -m enterprisesim.cli reconcile-opening-inventory
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-balance --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-valuation --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-wip --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli export-inventory --run opening-2021 --as-of 2021-01-01 --output inventory-opening.csv
```

## Matched commercial event demonstration

After seeding company and manufacturing data and explicitly activating a
manufacturing revision, the following commands reproduce a baseline/event
comparison over the three-month commercial horizon. All generated names must
be unused in the selected database.

```powershell
enterprisesim init-db
enterprisesim seed
enterprisesim seed-manufacturing
enterprisesim activate-manufacturing --design hybrid
enterprisesim simulate-economics --scenario baseline --run phase3b6-economics --seed 42
enterprisesim simulate-demand --economic-run phase3b6-economics --run phase3b6-baseline --start 2026-01-01 --end 2026-03-31 --seed 42
enterprisesim inject-commercial-events --economic-run phase3b6-economics --run phase3b6-events --start 2026-01-01 --end 2026-03-31 --seed 42 --events examples\commercial-events-q1-2026.json
enterprisesim price-demand --demand-run phase3b6-baseline --run phase3b6-pricing-base
enterprisesim price-demand --demand-run phase3b6-events --run phase3b6-pricing-events
enterprisesim generate-quotations --pricing-run phase3b6-pricing-base --run phase3b6-quotes-base --horizon 2026-03-31
enterprisesim generate-quotations --pricing-run phase3b6-pricing-events --run phase3b6-quotes-events --horizon 2026-03-31
enterprisesim simulate-quotations --run phase3b6-quotes-base --seed 42
enterprisesim simulate-quotations --run phase3b6-quotes-events --seed 42
enterprisesim generate-orders --quotation-run phase3b6-quotes-base --run phase3b6-orders-base --created-through 2026-03-31
enterprisesim generate-orders --quotation-run phase3b6-quotes-events --run phase3b6-orders-events --created-through 2026-03-31
enterprisesim generate-credit-snapshot --name phase3b6-exposure --date 2025-12-31 --profile normal
enterprisesim assess-credit --order-run phase3b6-orders-base --snapshot phase3b6-exposure --run phase3b6-credit-base --policy balanced --as-of 2026-03-31
enterprisesim assess-credit --order-run phase3b6-orders-events --snapshot phase3b6-exposure --run phase3b6-credit-events --policy balanced --as-of 2026-03-31
enterprisesim compare-commercial-events --baseline-demand phase3b6-baseline --event-demand phase3b6-events --baseline-quotation phase3b6-quotes-base --event-quotation phase3b6-quotes-events --baseline-order phase3b6-orders-base --event-order phase3b6-orders-events --baseline-credit phase3b6-credit-base --event-credit phase3b6-credit-events --as-of 2026-03-31
```

The comparison requires the same economic run, demand configuration and seed,
quotation policy and conversion seed, and credit policy. See
[commercial events](docs/commercial-events.md) for the assumptions and
interpretation of its output.
