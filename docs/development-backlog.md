# Development backlog and known limitations

This document records known limitations and deferred work through the
Phase 3C.6B material custody workstream.
It is a planning aid, not a commitment to implement every item in the listed
order.

## Current boundary

The application currently models synthetic economic conditions, customer
demand, indicative pricing, quotation conversion, accepted-quotation sales
orders, order backlog, run-scoped credit decisions against synthetic exposure
snapshots, dated run-scoped commercial events/customer-state projections, and
a synthetic 2021 inventory opening subledger, run-scoped supplier procurement
with isolated physical-receipt services, dated run-scoped MRP planning,
finite-capacity schedules, and isolated production orders with material-gated
release reservations, dated planning revisions, operation-level execution
evidence, and reservation-backed material custody/consumption. It does not
fulfil or dispatch orders,
create supplier/customer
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
  making 2021 stock available in later periods. Phase 3C.6B provides
  reservation-backed physical issues, operational consumption/return evidence,
  and outsourced raw-material custody; it does not yet model input/output
  transformation, yield/scrap accounting, finished goods, or dispatch.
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
- **Manufacturing execution completion and costing:** Phase 3C.6A records
  immutable operation evidence; Phase 3C.6B connects frozen material
  requirements to reservation-backed physical issues, internal and outsourced
  custody/consumption, and serviceable or quarantined returns. Neither phase
  posts manufacturing costs or WIP, records material transformation or
  finished goods, nor changes capacity commitments based on execution. Define
  and validate those transitions—including yield, scrap, production
  cancellation after work starts, and any execution-aware release policy—before
  changing the revision-2+ release gate. Do not equate release with production.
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

Phase 3C.5A adds executable production-order snapshots, recomputed batch BOM
requirements, run-isolated physical inventory gates, atomic material
reservation/release, release audits, and explicit released-unstarted
cancellation. It does not execute operations or consume materials. The 3C.5A-R
release controls add aggregate commercial commitment checks, separate material
reconstruction and SQLite writer serialization. Focused tests cover a 47-unit
order with a 37-unit cancellation and two competing release sessions.
PostgreSQL concurrency has not been tested.

A fresh isolated chronological probe used the same commercial population and
synthetic 2026 stock profiles: A (0%) released 0 of 532 orders, B (35%)
released 175 of 355, and C (70%) released 171 of 171. The remaining orders
were material-blocked and each branch validated. Subsequently, B posted 94
procurement receipts through 30 June 2026, with GBP 849,331.69 accepted and
GBP 4,232.73 quarantined inventory value. Reassessing its original schedule
released no further orders: 180 required replanning.

The inventory-run uniqueness constraint remains in place. Phase 3C.5A-R Part 1
implements successive dated revisions within one execution run, atomic
activation/supersession, immutable revision events, idempotent per-revision
generation, fresh MRP commitment snapshot checks, preserved released-order
history/reservations/pegging, predecessor release blocking, and historical
revision reporting. SQLite transaction locking coordinates revision
activation with generation, MRP planning, release and cancellation. Focused
tests cover a concurrent activation/cancellation race and verify that journals
and opening-inventory movements/snapshots remain unchanged. PostgreSQL locking
has not been integration-tested.

Phase 3C.5A-R Part 2 adds dated capacity continuity for revision schedules:
released order operation segments are carried into hourly work-centre machine
and facility direct-labour periods; dated cancellation frees slots from its
effective date; elapsed work remains explicitly unresolved; and superseded
unreleased work is excluded. Schedules persist the commitment snapshot and
fingerprint, allocate new work against remaining capacity, report deferred
quantities and capacity rollups, and independently reconstruct commitments for
validation. The revision 2+ release safety gate remains in force pending Part
3. This is aggregate work-centre capacity, not individual-machine assignment;
machine asset identity is not represented in the current schema. PostgreSQL
concurrency has not been integration-tested.

The Part 3 integrity pass now checks persisted production pegging against the
scheduled batch links, verifies released operation lineage and segment
workload totals, blocks transitions and releases when elapsed released work is
unresolved, and includes dated credit-status events and manual overrides in
MRP's commercial snapshot. Credit assessment, manual overrides, credit-status
changes, and commercial cancellation acquire the execution-run lock before
their write-side records. A focused regression confirms that an out-of-band
credit-status change after MRP/schedule creation makes activation reject the
stale commercial snapshot; another detects corrupted carried-forward machine
load.

At the Part 3A checkpoint, SQLite race and corruption coverage was incomplete
and no PostgreSQL integration harness existed. Part 3B supersedes that
checkpoint status with the focused coverage and opt-in migration harness
summarized below. PostgreSQL application/concurrency behavior remains
unverified.

For a future isolated PostgreSQL migration check on Windows, install the
optional `postgres` extra, start a disposable local container, then run Alembic
against its test-only database URL (the project pytest fixtures themselves
still use isolated SQLite databases):

```powershell
python -m pip install -e ".[postgres]"
docker run --rm --name enterprisesim-pg-test `
  -e POSTGRES_USER=enterprisesim_test `
  -e POSTGRES_PASSWORD=local_test_only `
  -e POSTGRES_DB=enterprisesim_test `
  -p 55432:5432 -d postgres:16
$env:ENTERPRISESIM_TEST_DATABASE_URL = "postgresql+psycopg://enterprisesim_test:local_test_only@127.0.0.1:55432/enterprisesim_test"
python -c "import os; from alembic import command; from alembic.config import Config; c=Config('alembic.ini'); c.set_main_option('sqlalchemy.url', os.environ['ENTERPRISESIM_TEST_DATABASE_URL']); command.upgrade(c, 'head'); command.check(c); command.downgrade(c, 'base'); command.upgrade(c, 'head'); command.check(c)"
docker rm -f enterprisesim-pg-test
```

This historical recipe only covers migrations and schema drift. The current
opt-in, isolated-schema migration harness is
`tests/test_postgresql_opt_in.py`; application concurrency, row-locking,
isolation and deadlock/retry behavior remain unverified.

The inventory-run uniqueness constraint ensures that one execution run owns
its branch's production commitments. Removing it alone would let separate runs
each count only their own released orders. Later MRP plans can carry forward
released commitments using the existing commitment snapshot. Part 1 now
provides same-run revision lineage, dated activation and supersession,
transactional locking, snapshot freshness checks, validation, and
as-of reporting. Part 2 carries released machine and labour commitments into
subsequent revision schedules. Part 3B retains the release gate on SQLite,
PostgreSQL, and unknown backends; revised schedules must not be presented as
operationally feasible while later-revision releases are blocked.

## Performance and test workflow

- The initial measured full-suite baseline was 145 tests in 516.18 seconds.
  PERF.1 introduced SQLite-backup-based isolated test fixtures and pytest
  categories; its resulting suite was 146 tests in 399.28 seconds.
- PERF.2 profiled SQL and CPU behavior without changing application logic.
  PERF.3 batched temporal order reads, reused operation-local customer states,
  and indexed economic observations within a run. Its final suite was 149
  tests in 283.75 seconds. The different test counts and single-run timings
  limit direct comparisons.
- The Phase 3C.5A-R Part 3 instrumented full run passed 159 tests in 876.03
  seconds. The plugin recorded 692.15 seconds across test call phases, 67.34
  seconds of SQL execution, 598,922 SELECT statements, and 123,171 flushes.
  The slowest revision scenario took 199.40 seconds and issued 184,844 SELECTs
  with 27,650 flushes; the largest measured contributors are repeated
  database-backed revision setup and validation work, not an individual slow
  SQL statement. The two next-slowest cases were the dated MRP commitment
  regression (63.13 seconds, 39,844 SELECTs) and the concurrent commercial
  freshness scenario (44.05 seconds, 26,784 SELECTs). The run also recorded
  25 scheduling and 42 MRP planning calls across the suite. This instrumented
  159-test run is not directly comparable with the earlier 158-test,
  1,224.80-second uninstrumented run; only one current environment was
  measured. No performance shortcut was applied because the evidence does not
  isolate a safe algorithmic correction.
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

## Phase 3C.5A-R Part 3B certification status

Part 3B keeps the revision 2+ production-release gate active on every backend.
The capability policy identifies SQLite as the certification target but
intentionally continues to report revised release as disabled; PostgreSQL and
unknown dialects are uncertified. The SQLite evidence assessment below passes,
but the code gate was not removed in this phase.

The focused corruption matrix is in
[`tests/test_execution_integrity_part3b.py`](../tests/test_execution_integrity_part3b.py).
It exercises revision-event history and predecessor lineage; missing and
duplicate MRP commercial commitments; missing and duplicate production
pegging; missing, duplicate and excessive material reservations; capacity
snapshot fingerprint and carried machine/labour load corruption; missing and
duplicate operation segments; invalid facility/work-centre identity;
cancellation chronology; release from a superseded revision; elapsed
commitments; generation idempotency; rollback; and SQLite writer-lock
contention followed by a complete-operation retry. Existing
`tests/test_mrp.py::test_independent_schedule_validator_detects_persisted_corruption`
continues to cover machine overlap, pooled-labour over-allocation and routing
precedence.

Part 3B also uses independent sessions for competing revision activations,
activation versus release, production cancellation, commercial cancellation
and credit changes, concurrent order generation, MRP and capacity snapshot
creation against cancellation, and inventory competition. Each race checks
final persisted revision/order state or verifies that a stale snapshot cannot
be activated. The inventory race is covered by
`tests/test_checkpoint_competition.py::test_competing_orders_share_stock`;
the earlier revision race is retained in
`tests/test_execution_plan_revision.py::test_revision_activation_serializes_with_released_order_cancellation`.

The elapsed-operation rule remains conservative: planned dates are not
execution evidence. A valid pre-overdue replanning demonstration is available
when a successor revision takes effect before carried-forward operations
elapse. The existing April 1 scenario demonstrates revision activation,
capacity projection and idempotent order generation while the release gate
remains active. After an operation has elapsed without evidence, transition
and release remain blocked. Part 4 must add explicit immutable execution
events for released/not-started, started, partially completed, completed,
suspended and cancelled work, with operation quantities, timestamps,
resource identity, consumed machine/labour hours and quality disposition
sufficient to reconcile remaining capacity. It must not synthesize completion
or apply unsupported capacity adjustments.

An opt-in PostgreSQL migration harness is available at
[`tests/test_postgresql_opt_in.py`](../tests/test_postgresql_opt_in.py). It
requires explicit opt-in and a DSN to a database ending in `_test`, checks that
the public schema is empty, and confines migration work to a temporary schema.
It does not certify PostgreSQL application behavior, row-level locking,
isolation, deadlock handling or retry behavior. PostgreSQL was unavailable in
the current environment (no PostgreSQL DSN or Docker executable); the harness
was skipped. No PostgreSQL result should be inferred from SQLite.

### Final verification and certification decision

- Focused regression selection, including the Part 3B corruption/concurrency
  matrix and the existing revision-capacity and cancellation regressions:
  **38 passed**.
- Final full suite: **195 passed, 1 skipped** (the opt-in PostgreSQL test),
  **724.35 seconds**. It ran with `--durations=20`; no test was weakened or
  removed.
- Isolated SQLite migration lifecycle: upgrade to head, Alembic schema check,
  downgrade to base, re-upgrade and schema check all passed. Alembic emitted
  the existing foreign-key cycle warning for execution/schedule tables.
- Accounting and opening subledgers: the full suite passed the opening
  balance-sheet assertions (£52m assets, £32m liabilities, £20m equity), the
  £12m / 150-row opening receivables reconciliation, and the revision scenario
  asserting original journal entries/lines and opening inventory movements
  and valuation are unchanged.
- Performance: the full suite measured 724.35 seconds versus the previously
  recorded 1,224.80-second run, but test counts and environment differ, so
  this is not evidence of an application-level speedup. The instrumented
  revision-capacity scenario took 199.38 seconds and recorded 184,846 SELECTs,
  27,651 flushes, 64,917 INSERTs and 18,235 UPDATEs; 28.92 seconds were inside
  SQL execution. That is effectively the same query/flush volume as the
  earlier Part 3A profile (184,844 SELECTs and 27,650 flushes). Repeated
  scenario construction and validation remain the dominant measured costs;
  no safe targeted application optimization was established.

**SQLite integrity certification: PASS.** The required corruption,
serialization, snapshot freshness, rollback/retry, migration, accounting and
opening-subledger checks pass. Recommend that a separate, reviewed change
enable revision 2+ release on SQLite only, retaining the elapsed-commitment
block and all existing commercial, material and capacity safety checks. This
Part 3B branch deliberately leaves the gate active. **PostgreSQL: NOT
CERTIFIED**; row locking, isolation, migration behavior on a live server and
application concurrency were not exercised.

**Part 4 status: BLOCKED / NOT COMPLETE.** The revision 2+ release gate
remains active on all backends. The attempted procurement-backed scenario did
not produce a positive additional release: accepted receipts arrived after
the relevant scheduled operations had elapsed, leaving no not-yet-started,
fully fundable orders to release safely. The scenario did not infer production
completion, adjust inventory or capacity, or bypass validation. See
[`production-execution.md`](./production-execution.md#part-4-revised-release-assessment)
for the observed chronology and gate status.

**Part 4R historical assessment: execution evidence was a blocker.** The focused
scenario demonstrated a revision-2 order of 9.604980 units passing commercial,
physical-material and internal machine/labour schedule checks after accepted
receipts, but it was not fully release-eligible. Its previously released order
had an outsourced WC1 operation scheduled 2026-03-31 through 2026-04-05, with
no execution evidence at the 2026-05-16 revision date. Internal operations
were scheduled for 2026-06-01 and were not elapsed. The current capacity
projection omits outsourced operations, so its zero unresolved capacity count
cannot establish that outsourced processing completed. The fully eligible
additional quantity was therefore zero; the backend gate remained active.
Phase 3C.6A adds a valid evidence path for newly simulated work but does not
backfill or resolve this historical order.

The scheduler does not expose a proven defect: MRP tracks dated expected
procurement supply, while scheduling labels batches conditional but does not
defer them to receipt dates or allocate anticipated supply per batch. Physical
release still checks stock and reserves it transactionally. A test-fixture
countable-material rounding shortfall (21 supplied against 22 required in an
earlier draft) was corrected by ceiling the initial batch quantity and
recording the receipt before the final MRP snapshot; no application balance
code changed.

Do not remove the SQLite gate based on this partial readiness result. Phase
3C.6A now supplies an operation-level evidence path for a newly simulated run;
the historical Part 4R order is intentionally not backfilled. Its remaining
dependency is execution-aware planning that reconciles completed and
remaining quantities, quality, actual resource usage, elapsed operations and
outsourced commitments before any revised release can be considered.
PostgreSQL enablement remains a separate, uncertified workstream.

## Phase 3C.6A operation execution evidence

The immutable evidence ledger is implemented on branch
`phase-3c6a-operation-execution-evidence`. Events are serialized on the
execution-run lock, tied to the originating plan revision and frozen operation,
ordered per operation, idempotent on retry, and corrected only through an
append-only reversal. Outsourced operations require a registered supplier/job
relationship, full-batch handoff, supplier-start evidence before return, and
quantity-conserving accepted/rejected disposition. Partial-batch transfer is
not supported. Reports reconstruct historical states and show elapsed work
without sufficient evidence, including outsourced steps. Evidence does not
change stock, reservations, schedule snapshots, capacity commitments, or
accounting.

The Phase 3C.5A-R revision-2+ release gate remains enabled on every backend.
Phase 3C.6A does not resolve existing historical commitments, remove the
gate, certify PostgreSQL, or implement material custody, WIP/cost accounting,
finished goods, dispatch, or execution-aware replanning.

## Phase 3C.6B material custody

The material-custody ledger connects production material requirements to the
authoritative inventory movement and reservation ledgers. Operation-specific
material support is claimed only where the BOM's source-routing sequence is
explicitly frozen. SQLite issue operations serialize on the execution-run lock;
the physical issue and reservation release are atomic. Return valuation
preserves the original issue value, while operational custody values remain
outside the general ledger. The revision-2+ release gate remains enabled;
PostgreSQL is not certified.

Review added focused checks for idempotency payload mismatch, transaction
rollback after the physical inventory write, and independent detection of a
corrupted issue valuation. The material-custody test module now passes all four
tests. Before those review additions, the full SQLite suite reported 200
passed and 1 skipped in 971.86 seconds; the skipped test is the opt-in
PostgreSQL migration harness. An isolated SQLite Alembic lifecycle passed
upgrade-to-head, schema-drift check, downgrade-to-base and re-upgrade-to-head;
the drift check reported no new operations. Migration checks emit the existing
SQLAlchemy warning about mutually dependent execution-run and schedule-run
foreign keys. The full suite must be rerun against the final implementation.
Opening balance-sheet, receivables and inventory reconciliation regressions
passed in the earlier full run. PostgreSQL remains unverified.

Remaining design work includes input/output transformation, WIP and
manufacturing costing, finished-goods inventory, and how reconciled execution
evidence can release dated machine/labour capacity without treating elapsed
plans as completion.
