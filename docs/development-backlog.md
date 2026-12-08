# Development backlog and known limitations

This document records known limitations and deferred work after Phase 3C.4.
It is a planning aid, not a commitment to implement every item in the listed
order.

## Current boundary

The application currently models synthetic economic conditions, customer
demand, indicative pricing, quotation conversion, accepted-quotation sales
orders, order backlog, run-scoped credit decisions against synthetic exposure
snapshots, dated run-scoped commercial events/customer-state projections, and
a synthetic 2021 inventory opening subledger, run-scoped supplier procurement
with isolated physical-receipt services, and dated run-scoped MRP planning. It
does not yet model production execution, fulfilment, dispatch, supplier invoices,
revenue recognition, operational accounting or financial statements driven by
simulated commercial activity.

Economic, demand, pricing, quotation and customer-conversion assumptions are
synthetic. They are deterministic/configurable where implemented, but are not
empirically calibrated. Purchase requests, proposed prices, accepted
quotations, orders and backlog must not be interpreted as realised sales or
accounting results.

## Deferred functional work

- **Synthetic acquisition identities:** acquisitions currently activate an
  existing fictional customer profile as an inactive prospect in the event
  run. Add a validated, run-scoped synthetic customer identity and attributes
  before modeling acquisition beyond the current demonstration.
- **Commercial event calibration:** current event rates, weights, magnitudes,
  durations and impacts are illustrative assumptions, not empirically
  calibrated behavior. Define suitable evidence and validation before
  presenting event scenarios as forecasts.
- **Inventory continuity and production execution:** connect inventory
  movement services to a continuous procurement/production history before
  making 2021 stock available in later periods. Add production scheduling,
  material consumption, yield/scrap and dispatch only after their operational
  rules and accounting treatment are defined.
- **Inventory costing integration:** validate receipt provenance, lot/batch
  rules, cost adjustments and reservation-to-issue lifecycle against
  operational workflows. The current weighted-average implementation is a
  movement foundation, not a complete cost accounting model.
- **Supplier and purchasing calibration:** synthetic supplier commercial
  profiles, price adjustments, capacity, reliability, quality, freight and
  policy weights are illustrative. Replace them with effective-dated,
  authorized supplier data and calibrated outcome models before operational
  use.
- **Procurement-to-accounting interface:** define legal title transfer,
  valuation, VAT/duties, invoice matching, accruals and accounts-payable
  treatment before adding supplier invoices or journals. Current receipts are
  an explicitly synthetic physical-receipt valuation convention only.
- **Procurement continuity:** connect requisitions to continuous material
  planning and production consumption before using received stock to support
  manufacturing or customer fulfillment. MRP now proposes dated requirements
  and can release material requisitions, but the Q1 procurement demonstration
  is isolated and does not continue the opening 2021 subledger.
- **Production execution:** finite-capacity schedules now provide deterministic
  work-centre and facility-labour calendars over MRP snapshots. Define
  operational authorization, machine/skill calendars, production orders,
  material reservations/issues, output/yield capture, quality, and WIP
  accounting before execution.
- **Scheduling calibration and optimization:** current dispatch rules,
  calendars, maintenance, practical utilization, labour pooling, and downtime
  are illustrative. Validate shift-specific staffing and machine data, and
  compare heuristic schedules with governed operating plans before treating
  them as feasible commitments.
- **MRP policy calibration:** safety stock, batch/lot sizing, critical-material
  categories, and synthetic inventory demonstration factors are illustrative.
  Calibrate these against governed operating data before using plans as
  forecasts or purchasing authority.
- **Order fulfilment:** record partial and complete fulfilment, actual
  delivery dates, cancellations and amendments with auditable event histories.
  The current order foundation deliberately generates no fulfilment events.
- **Accounting integration:** define and validate the accounting treatment
  before introducing operational journals, invoicing, revenue recognition,
  receivables, cash receipts or accounting FX movements. Preserve the existing
  opening balances and opening receivables reconciliation.
- **Credit exposure continuity:** replace synthetic demonstration snapshots
  with simulated receivables only when a continuous payment and accounting
  history exists. Reservation-to-receivables transfers must be atomic to
  prevent double-counting.
- **Commercial response realism:** review the synthetic conversion and
  response-time assumptions when calibration evidence is available. Do not
  describe the current model as observed customer behaviour.

## Deferred technical work

- **PostgreSQL verification:** the schema is designed for PostgreSQL, but the
  project has not been integration-tested against a live PostgreSQL instance.
- **Database growth and report performance:** exercise demand, quotation and
  order reporting at larger volumes; add indexes or query restructuring only
  where measured workloads justify them.
- **Lifecycle concurrency:** validate duplicate order generation and event
  updates under concurrent workers and database isolation modes before
  supporting parallel processing.
- **Contract and export stability:** formalize versioned public schemas for
  CLI JSON and CSV outputs before treating them as long-lived integration
  contracts.
- **Validation automation:** retain the full pytest suite and Alembic
  autogeneration check as baseline gates; add automated type checking, linting,
  migration upgrade/downgrade coverage and supported-database integration
  tests when their tooling and CI environment are established.
- **Repository hosting and collaboration:** this baseline is local only. No
  remote repository, CI pipeline, release process or contribution workflow has
  been configured.

## Baseline verification

After Phase 3B.5, the full SQLite test suite reports 120 passing tests and the
database is at Alembic head `f57ac81a6b3b`. The opening balance sheet and
receivables still reconcile; the original opening journal remains unchanged.
These results should be re-run when code or schema changes and are not
guarantees about another database or runtime environment.

Phase 3B.6 adds migration `2b93f2c0e751`, run-scoped commercial events,
customer-state projections, and a matched three-month scenario interface.
The verified Phase 3B.6 baseline is 123 passing SQLite tests, Alembic head
`2b93f2c0e751` with no detected schema drift, GBP 52,000,000 opening assets
balanced by GBP 32,000,000 liabilities and GBP 20,000,000 equity, and 150
opening receivables reconciling to GBP 12,000,000. The event integration tests
confirm no journal additions. These are local results for this revision, not
guarantees about another database or runtime environment.

Phase 3C.1 adds the inventory schema, synthetic 2021 opening stock, explicit
legacy-unallocated WIP batches, weighted-average movement/reservation
services, and dated inventory reports. Final verification results for this
phase are recorded in the completion summary and should be refreshed whenever
the schema or inventory behavior changes.

Phase 3C.2 adds supplier commercial profiles and discounts, purchasing runs,
requisitions and selection, purchase orders and events, deterministic delivery
simulation, and atomic inventory receipts. Verification of this phase must be
rerun for the final revision; no prior baseline result applies to later edits.

Phase 3C.3 adds dated, run-scoped MRP snapshots and atomic release of material
proposals to procurement requisitions. Planning, matched stock scenarios,
procurement receipt netting, and requisition release must be reverified against
the current database revision; no completed test or migration results are
asserted here.

Phase 3C.4 corrects MRP standard-cost extension and adds run-scoped finite-
capacity schedule projections over MRP runs. The heuristic is not an execution
authorization or optimizer; verify migration, cost reconciliation, capacity
bounds, matched policies, and preservation of opening subledgers on the final
revision.

Phase 3C.4-R adds independent persisted-schedule validation, SKU and
customer-order service reporting, monthly setup/processing capacity rollups,
and a matched A/B/C, sequencing-policy, capacity-sensitivity, and
post-procurement demonstration. Remaining work includes batch-level material
allocation/readiness proof, validated machine/operator calendars and skills,
and review of synthetic capacity assumptions before schedules can inform
production release. The validator reports these material-allocation limits as
unsupported rather than claiming physical feasibility.
