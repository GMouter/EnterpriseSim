# Development backlog and known limitations

This document records known limitations and deferred work through the
Phase 3C.5A production-release checkpoint.
It is a planning aid, not a commitment to implement every item in the listed
order.

## Current boundary

The application currently models synthetic economic conditions, customer
demand, indicative pricing, quotation conversion, accepted-quotation sales
orders, order backlog, run-scoped credit decisions against synthetic exposure
snapshots, dated run-scoped commercial events/customer-state projections, and
a synthetic 2021 inventory opening subledger, run-scoped supplier procurement
with isolated physical-receipt services, dated run-scoped MRP planning,
finite-capacity schedules, and, in the uncommitted Phase 3C.5A work, isolated
production orders with material-gated release reservations. It does not
execute production, fulfil or dispatch orders, create supplier/customer
invoices, recognize revenue, or post operational accounting.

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
- **Production execution:** scheduled batches can now generate run-isolated
  production orders and reserve materials for authorized release. Still define
  actual starts/completions, operator/machine execution, material issues,
  yield/scrap realization, quality dispositions, WIP costing, output capture,
  and production cancellation after work has started. Do not equate release
  with production.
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

The uncommitted Phase 3C.5A work adds executable production-order snapshots,
recomputed batch BOM requirements, run-isolated physical inventory gates,
atomic material reservation/release, release audits, and explicit
released-unstarted cancellation. It does not execute operations or consume
materials. **This phase is not yet a completed baseline:** the independent
validator recomputes BOM requirements using the same helper as order
generation, so it is not an independent calculation. Customer cancellation
is checked against each batch's pegging separately rather than against the
combined quantity across batches. In an isolated checkpoint probe, five
batches pegged to a 47-unit order remained individually eligible after a
37-unit cancellation, although only 10 units remained.

The matched release demonstration on a copy of the original scheduling
database created 532 A orders, all material-blocked, then failed while
processing B with `inventory events must be recorded in chronological order`.
B already contained later-dated receipts through 16 May 2026, so a 31 March
reservation could not be inserted into that history. B's 355 orders were
generated, but its release transaction rolled back and C was
not run. The existing A/B/C test uses three empty-stock branches and does not
demonstrate the requested matched stock and procurement effects. An isolated
sequential competition test released one of two orders, blocked the other for
material shortage, and preserved physical inventory pools. A positive
supplier-receipt-to-release example, corruption tests for independent release
validation, and concurrent allocation verification remain outstanding. Resolve
these controls and rerun the applicable release, accounting, migration, and
regression checks before accepting the phase.

## Performance and test workflow

- The initial measured full-suite baseline was 145 tests in 516.18 seconds.
  PERF.1 introduced SQLite-backup-based isolated test fixtures and pytest
  categories; its resulting suite was 146 tests in 399.28 seconds.
- PERF.2 profiled SQL and CPU behavior without changing application logic.
  PERF.3 batched temporal order reads, reused operation-local customer states,
  and indexed economic observations within a run. Its final suite was 149
  tests in 283.75 seconds. The different test counts and single-run timings
  limit direct comparisons.
- On the same seeded test calls, uninstrumented commercial-event comparison
  fell from 56.17 to 14.02 seconds, MRP/scheduling/release from 13.07 to 7.98
  seconds, and pricing from 8.37 to 1.88 seconds. Instrumented SELECT counts
  fell respectively from 54,168 to 18,302 and 18,942 to 17,162 for the first
  two calls; pricing remained at 2,322. Fixture setup was excluded.
- Run `python -m pytest -m unit`, `python -m pytest -m integration`, or
  `python -m pytest -m scenario` for a category. The command
  `python -m pytest --durations=20` still runs the full suite.
- With the uncommitted Phase 3C.5A tests and profiling plugin present, run the
  following in PowerShell to reproduce the targeted instrumented measurements.
  Remove `PERF3_INSTRUMENT` and use a different report path for wall-clock
  measurements. The plugin and one selected scenario depend on that uncommitted
  phase, so the command is not standalone at the committed baseline.

  ```powershell
  $env:PERF3_REPORT = "$env:TEMP\perf3-instrumented.json"
  $env:PERF3_INSTRUMENT = "1"
  python -m pytest -q -p benchmarks.perf3_profile `
    tests\test_pricing.py::test_run_reproducibility_isolation_and_ledger `
    tests\test_commercial_events.py::test_insolvency_restricts_credit_and_comparison_preserves_ledgers `
    tests\test_mrp.py::test_execution_run_generation_and_empty_stock_release_are_idempotent
  Remove-Item Env:PERF3_INSTRUMENT, Env:PERF3_REPORT
  ```
- Defer further database and Python-loop work until measured on representative
  datasets. Candidate areas include reservation/validation query volume,
  flush frequency, repeated scheduling calendar calculations, and measured
  composite indexes. Do not compare instrumented timings with uninstrumented
  timings or introduce global caches for dated simulation state.
