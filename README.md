# EnterpriseSim - company, economics and manufacturing planning

EnterpriseSim models Meridian Industrial Systems Ltd and currently simulates
synthetic economic conditions, customer demand, pricing, quotations, sales
orders and order backlog. Production, fulfilment and operational accounting
remain under development; the current simulation does not generate production
activity, dispatches, recognised revenue or operational accounting entries.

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
