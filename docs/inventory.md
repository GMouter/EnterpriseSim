# Inventory foundation and opening subledger

Phase 3C.1 adds inventory masters, an explicitly synthetic 1 January 2021
opening subledger, legacy WIP batches, dated movement services and reports.
This is not an operational production, procurement or fulfilment simulation.
It posts no journals and does not make the 2021 stock available to commercial
demonstrations in 2026.

## Inventory model

`InventoryItem` links either an existing material or product to a stock
category, unit, quantity precision and existing control account. Manufactured
products have separate WIP and finished-goods item records; resale inventory
has its own category. Service products have no inventory item. Material
categories Steel, Aluminium and Castings are classified as raw materials;
the other configured material categories are purchased components.

Each configured facility has a logical warehouse with seven locations:
material storage, component storage, production staging, WIP, finished goods,
quality quarantine and dispatch staging. The current master therefore has two
warehouses and fourteen locations. Countable `each` items use whole-unit
quantities. Other units retain up to six decimal places; physical units are
never summed across incompatible items.

An `InventoryRun` scopes all balances, movements and reservations. The
`opening-2021` run is immutable. New operational or demonstration runs start
empty and do not inherit opening stock. This prevents a dated opening balance
from being treated as current 2026 availability without the intervening
procurement and production history.

The valuation pool is company, inventory item and facility within one run.
Its carrying value is exact GBP stored as integer pence; quantities are
`NUMERIC(24,6)`. Item/location quantities are kept separately from pooled
carrying value. Location-level values in reports allocate the pool value by
physical quantity, with any penny residual assigned deterministically.
Standard cost, replacement cost and market value are distinct concepts; the
opening allocation does not automatically revalue when standard costs change.

## Synthetic opening allocation

The opening detail is a reproducible illustration, not a reconstruction of
verified 2021 physical records. It reconciles to the existing opening journal
without changing it:

| Existing control | Opening amount | Subledger categories |
|---|---:|---|
| 1200 Raw materials | GBP 4,000,000 | Raw materials and purchased components |
| 1210 Work in progress | GBP 3,000,000 | Legacy WIP batches |
| 1220 Finished goods | GBP 5,000,000 | Manufactured finished goods and resale inventory |

The 4m raw-material control contains both configured raw materials and
purchased components because the existing chart has no separate component
control account. Item/facility allocations use annual reference manufacturing
mix, active BOM quantities, BOM scrap, active routing yield and GBP material
purchase prices. Thus requirements differ by item and facility; no equal-share
allocation is used.

Finished goods are allocated using each product's annual reference mix and
active unit cost. Manufactured items use the active manufacturing cost
calculator; resale items use their configured standard cost. The single resale
product is allocated between facilities using the configured factory employee
shares because it has no manufacturing facility assignment. Services are
excluded. WIP is allocated across manufactured products using annual reference
mix multiplied by active standard cost, with each synthetic batch assigned to
that product's configured facility.

The complete 4m/3m/5m controls are apportioned with a deterministic
largest-remainder calculation to the nearest penny. Whole-unit stock
quantities are derived by rounding the allocated value divided by the
reference unit cost; fractional material quantities retain six decimal
places. Each opening movement stores the reference unit carrying cost and an
explicit `valuation_adjustment_gbp` equal to the difference between the
allocated carrying amount and rounded quantity times reference cost. The
adjustment makes the control-account amount exact rather than hiding a
rounding plug. Inventory balances retain the allocated carrying amount as
authoritative.

WIP batches contain planned quantity, product, facility, opening stage,
production date, provenance and a cost component reconciliation. There is no
historical operation-progress or accumulated component-cost evidence, so
material, labour and other conversion costs are zero and the entire 3m is
explicitly recorded as `unallocated_legacy_cost`. The stage is
`legacy_stage_unrecorded`; it does not imply a known routing operation. These
costs are not also represented as raw-material stock.

Synthetic lot/batch identifiers and dates precede the opening date. Seeding
uses the active manufacturing revision and a source fingerprint. Repeating the
same seed is idempotent; a different source fingerprint is rejected instead
of overwriting the existing snapshot. Opening subledger movements do not post
to the general ledger a second time.

## Movement and reservation services

`receive_inventory`, `issue_inventory`, `transfer_inventory`,
`adjust_inventory`, `quarantine_inventory` and
`release_quarantined_inventory` write immutable, dated, run-scoped movement
records and update cached pool/location balances in one transaction. The
service methods own their transaction and require a SQLAlchemy session without
an active transaction. Callers must provide stable idempotency keys and
reasons. Events must be supplied chronologically within their run; as-of
reports include only movements and reservation events dated on or before the
requested date and reject dates outside a bounded run. In particular,
`opening-2021` reports cannot be queried as if they were 2026 stock.

Receipts add exact GBP carrying value to the item/facility weighted-average
pool. Issues use the current pool average, rounded to the nearest penny. If an
issue empties the pool, it removes the entire remaining carrying amount so no
rounding residual is left on a zero-quantity balance. Internal transfers and
quarantine/release movements preserve the pool quantity and value. Quarantined
stock cannot be issued or reserved. Reservations are separate from physical
movements and carrying value; reserve and partial-release events are retained
as dated history. Negative physical or available stock, over-reservation,
fractional counts for countable items, mismatched facilities, invalid dates
and duplicate idempotency keys are rejected.

The service is a foundation only. It does not create purchase orders, execute
production, consume BOMs, dispatch goods, invoice customers, transfer
reservations to receivables or write accounting journals. There is no opening
stock continuity from 2021 to the 2026 commercial runs.

## CLI

After database/company/manufacturing setup and explicit activation:

```powershell
.\.venv\Scripts\python.exe -m enterprisesim.cli init-db
.\.venv\Scripts\python.exe -m enterprisesim.cli seed
.\.venv\Scripts\python.exe -m enterprisesim.cli seed-manufacturing
.\.venv\Scripts\python.exe -m enterprisesim.cli activate-manufacturing --design hybrid
.\.venv\Scripts\python.exe -m enterprisesim.cli seed-opening-inventory
.\.venv\Scripts\python.exe -m enterprisesim.cli reconcile-opening-inventory
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-locations
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-balance --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-valuation --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli inventory-wip --run opening-2021 --as-of 2021-01-01
.\.venv\Scripts\python.exe -m enterprisesim.cli export-inventory --run opening-2021 --as-of 2021-01-01 --output inventory-opening.csv
```

The default database URL is used unless `--database-url` precedes the
subcommand or `ENTERPRISESIM_DATABASE_URL` is set. Inventory run reports take
an explicit `--as-of` date. The default report run is `opening-2021`; no 2026
inventory snapshot is seeded.

## Limitations

- The allocations and lot dates are synthetic assumptions, not verified
  historical stock records.
- Opening valuation is allocated from configured costs and reference demand;
  it is not evidence of historical cost, net realisable value, replacement
  cost or market value.
- WIP stage and detailed accumulated costs are unavailable and remain
  explicitly unallocated.
- Weighted-average movement services are tested using isolated, non-accounting
  runs. No procurement, production, dispatch or inventory accounting is
  simulated.
- SQLite is the tested default; PostgreSQL migration compatibility is designed
  but has not been integration-tested against a live server.
