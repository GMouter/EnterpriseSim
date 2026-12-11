# Database schema

Primary keys are integer IDs except `currencies.code`. All listed relationships
are foreign keys; required fields are non-null. Natural uniqueness constraints
protect company names, company-scoped names/codes, annual periods, exchange-rate
dates by currency pair, and journal references by company.

| Table | Purpose and principal fields |
|---|---|
| `currencies` | Three-letter code and name. |
| `companies` | Name, location, industry, reporting currency, revenue target, workforce/facility counts, margin targets and random seed. |
| `facilities` | Company, name and location. |
| `departments` | Company and name. |
| `product_divisions` | Company, name and annual revenue target. |
| `products` | Division and name. |
| `customers`, `suppliers` | Company, name and transaction currency. |
| `exchange_rates` | Base/quote currencies, date and positive rate. |
| `fiscal_periods` | Company, year, inclusive start/end dates and open flag. |
| `accounts` | Company, code, name, classification, normal balance, postability. |
| `journal_entries` | Company, fiscal period, unique reference, posting date and description. |
| `journal_lines` | Entry, account, debit and credit in integer minor units. |
| `alembic_version` | Current schema revision. |

Facilities and departments are company-level placeholders rather than invented
precise site locations or headcount allocations. Products, customers, suppliers
and exchange rates have schemas but are intentionally unpopulated because no
such identities or rates were specified. The two facilities are named
“Manufacturing facility 1” and “Manufacturing facility 2”, both with the
specified regional location. Five functional departments are illustrative.
Periods are annual calendar years 2021-2030, including forecast containers.

The chart includes assets, contra-assets, liabilities, equity, revenue and
manufacturing/operating expenses with normal debit/credit sides. Accounts have
no stored running balances. See `chart.py` for the detailed account list.

Phase 2 adds economic variable definitions, run and scenario snapshots, shocks,
monthly regimes and run-scoped observations with provenance. Economic FX is
separate from the unscoped accounting rates; see [economics](economics.md).

Phase 3A adds `factory_profiles` and `cost_centres`, `product_profiles`,
`materials`, `bom_versions` and `bom_lines`, `work_centres` and
`routing_operations`, `workforce_plans`, `customer_profiles`,
`supplier_profiles`, and `supplier_materials`. Profile primary keys reference
existing facility, product, customer or supplier IDs; they do not replace
Phase 1 records. Planning prices, salaries, credit limits and machine costs use
integer minor units via `MoneyType`; quantities and time use fixed-precision
decimal columns. BOMs reference materials only, preventing a circular
product/BOM graph by construction. The database enforces primary, foreign,
unique and selected check constraints; higher-level unit, coverage and
cross-entity checks require the validation service. See
[manufacturing](manufacturing.md) for formulas and limitations.

Phase 3B.6 adds `commercial_event_runs`, `commercial_events`,
`customer_state_projections`, and `commercial_contract_demand`. These are
attached to a single company demand run and preserve immutable event inputs,
dated projected customer state, and incremental contract demand. They do not
add accounting journals or mutate customer master rows. See
[commercial events](commercial-events.md) for state transitions, reports, and
synthetic assumptions.

Phase 3C.1 adds `inventory_items`, `inventory_warehouses`,
`inventory_locations`, `inventory_runs`, `inventory_balances`,
`inventory_location_balances`, `inventory_movements`,
`inventory_reservations`, `inventory_reservation_events` and
`inventory_wip_batches`. The inventory item table reuses material and product
masters, stores a specific control-account mapping and distinguishes fractional
from countable units. Each inventory balance is a run/item/facility
weighted-average pool; physical location quantities are stored separately.
Movements and reservation events are dated, uniquely keyed and immutable
through the service boundary. The canonical 2021 run is isolated from empty
operational/demonstration runs and does not update journal lines. See
[inventory](inventory.md) for the allocation method, temporal boundary,
control reconciliation and movement semantics.

Phase 3C.2 adds `supplier_commercial_profiles` and
`supplier_volume_discounts`, plus `procurement_runs`,
`purchase_requisitions`, `supplier_selections`, `purchase_orders`,
`purchase_order_lines`, `purchase_order_line_events`, `goods_receipts`, and
`inventory_receipt_postings`. Procurement runs reference an economic run and a
dedicated inventory run. Supplier price inputs and policy configuration are
versioned/snapshotted; requisitions, selections, PO lifecycle events, delivery
outcomes, and receipt-to-inventory links are retained for as-of reports.
Goods-receipt inventory movements are separate from accounting journal lines.
See [procurement](procurement.md) for temporal, valuation, and source-document
semantics.

Phase 3C.3 adds `mrp_runs`, `mrp_order_lines`, `mrp_production_plans`,
`mrp_operation_plans`, `mrp_material_plans`, `mrp_service_plans`,
`mrp_resale_plans`, and `mrp_releases`. MRP runs link specific order, credit,
inventory, manufacturing, and optional procurement sources and retain as-of
dates, policy snapshots, and input fingerprints. Result rows are run-scoped;
released material plans link to procurement requisitions. MRP rows are planning
records, not stock movements, reservations, production orders, or journal
entries. See [MRP](mrp.md) for the calculation and temporal boundaries.
An optional `mrp_commitment_snapshots` row records the execution branch and
dated released-production input used by one MRP run.

Phase 3C.4 adds `production_schedule_runs`,
`production_schedule_batches`, `production_schedule_batch_orders`,
`production_schedule_operations`, `production_schedule_segments`, and
`production_schedule_capacity_periods`. Each schedule is tied to one MRP,
credit, inventory, commercial simulation, and manufacturing revision branch.
Batch-to-order pegging, operation precedence, time segments, and hourly
machine/facility-labour capacity are retained per run. These are immutable
planning projections; they do not represent production orders, material
reservations, inventory movements, or accounting entries. MRP order lines
separately retain existing inventory carrying value, incremental planned
standard cost, and unsupported cost exposure. See
[production scheduling](scheduling.md) for assumptions and validation rules.

Phase 3C.5A adds `manufacturing_execution_runs`, `production_orders`,
`production_order_pegging`, `production_order_operations`,
`production_material_requirements`, `production_material_reservations`,
`production_order_events`, and `production_release_audits`. Execution runs
retain source schedule/MRP/commercial/credit/manufacturing/procurement lineage,
an isolated inventory-run link, effective configuration and input fingerprints.
`execution_plan_revisions` records revision 1 for each run, its source MRP and
schedule, effective date and input hash; generated production orders link to
their source revision. `execution_plan_revision_events` stores immutable, dated activation and
supersession state. Later revisions require fresh execution-specific MRP and
capacity commitment snapshots. `production_schedule_runs` stores the
execution-run identity, as-of date, canonical capacity snapshot and fingerprint
used by a revised schedule; `production_schedule_capacity_periods` separates
carried-forward committed hours from newly allocated hours. Capacity is
aggregated hourly by work centre for machines and facility for direct labour.
Later revisions remain unable to authorize releases under the retained safety
gate.
Production orders are generated only for scheduled batches and freeze their
effective BOM, routing, and customer-order pegging. Dated events preserve
release blocks, release, and explicit cancellation. Physical reservation
records link back to immutable inventory reservation events; they do not
change stock quantities, carrying values, or journal lines. Release audits
capture physical inventory hashes before/after. See
[production order release](production-execution.md) for release gates,
quantity derivation, isolation, reporting, and exclusions.

Phase 3C.6A adds `outsourced_processing_jobs` and
`production_operation_execution_events`. An outsourced job links one frozen
outsourced operation to a supplier, an external job reference, an authorized
full-batch input quantity and unit, plus an optional supplier-profile-validated
outsourced-processing purchase-order line. Execution events link the
production order, operation, originating plan revision, optional external job,
per-operation sequence, effective and recorded timestamps, six-decimal
quantity, accepted/rejected disposition, actual machine/labour hours, evidence
source/reference, idempotency key and optional reversal target. SQL constraints
enforce core identity, uniqueness and non-negative values; the execution
service serializes writers on the execution-run lock, validates state and
lineage, and ORM listeners reject update/delete of evidence and external job
records. The tables record operational evidence only: they do not represent
inventory transfers/issues, capacity release, WIP or financial journals.

Phase 3C.6B adds optional `bom_lines.operation_sequence` source-routing
allocations, `production_material_events`, and
`production_operation_material_evidence`. The frozen BOM retains the source
routing sequence; order generation resolves it to the ordered execution
operation. Unallocated legacy BOM lines preserve the existing manufacturing
master fingerprint; adding a non-null allocation becomes a fingerprinted
master-data change. Material issue events reference both the authoritative
`inventory_movements` issue and the inventory reservation being released.
Subsequent consumption, serviceable/quarantined returns, and outsourced
handoff/consumption/return events conserve quantity and carrying value against
that issue. Material returns create normal inventory receipts at the original
issue valuation; they do not restore the production reservation. Operation
progress or outsourced operation handoff can link to material evidence only
when the frozen BOM explicitly allocates the material to that operation.
Material custody is an operational subledger and does not create general-ledger
postings, WIP, or finished goods. See
[production execution](production-execution.md#material-custody-and-consumption-evidence-phase-3c6b)
for event and validation semantics.
