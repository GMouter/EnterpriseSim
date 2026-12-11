# Production order release foundation

Phase 3C.5A turns scheduled batches into run-scoped production orders and
authorizes release only when the persisted schedule, dated commercial
eligibility, and usable physical inventory all permit it. A release reserves
materials atomically; it does not start or execute production.

## Run and source lineage

An execution run references one scheduling run, its MRP/order/credit sources,
the company simulation and manufacturing revision, an inventory run, and the
schedule's optional procurement run. Execution runs are isolated by their
inventory-run identity. The selected inventory run must be non-opening, cover
the schedule dates, and have the same dated stock/reservation snapshot as the
schedule's MRP inventory at the execution as-of date. This permits a separate
inventory branch for alternative execution policies without carrying one
branch's reservations into another.

The execution run freezes its release configuration and input fingerprint.
Every new execution run creates an initial `execution_plan_revisions` record
with revision number 1, the original MRP and schedule, effective date and
execution input hash. Each generated production order links to that revision;
its original schedule, pegging, events, operations and reservations remain
unchanged. Existing runs and orders are backfilled during migration. Backfilled
creation timestamps record migration time, not the original creation time.
Revision records and their dated activation/supersession events are immutable
through the ORM. Migration backfills the initial revision as active.

The order's revision foreign key is nullable at the database level so SQLite
can add it without rebuilding a populated orders table referenced by other
tables. Migration backfills every existing order; generation assigns it, and
generation, release and validation reject or report missing or incorrect
revision links. Direct database writes can still insert a null link.

Orders are generated idempotently from the active revision's scheduled batches
only. Source demand, orders, credit decisions, schedules, procurement records,
and accounting data are not mutated. A released order remains an authorization
and reservation record, not evidence that production occurred.

## Dated replanning revisions (Phase 3C.5A-R)

`create-production-plan-revision` atomically adds and activates the next
revision in the same execution run. Its MRP run and schedule must use the same
execution inventory branch, company, sales-order and credit runs, manufacturing
revision, and matching effective/as-of dates and planning horizon. The MRP run
must carry a commitment snapshot for this execution run. Activation compares
that dated snapshot with persisted released commitments; stale snapshots are
rejected. Commercial demand and credit status are rebuilt from dated order
cancellations, credit decisions, order credit-status events, and manual
overrides. A changed MRP commercial snapshot blocks activation. Credit
assessment, manual overrides, credit-status changes, and order cancellation
serialize on the execution-run lock before changing their commercial records.
Effective dates must advance the revision chain and cannot precede
already-recorded order events.

Activation appends a supersession event for the prior revision and an active
event for the new revision in one transaction. It also appends a dated
`plan_revision_superseded` resource block to each unreleased, uncancelled order
from the prior revision. Previously released orders, their reservations,
commercial pegging, and all prior events remain unchanged. The inventory-run
uniqueness constraint remains in force.

Revision-aware scheduling projects released production-order operation
segments into dated machine and direct-labour capacity periods. The projection
retains the originating order and plan revision, and records the effective
cancellation date. Segments from cancelled orders stop occupying capacity on
the cancellation date; elapsed segments remain commitments and are explicitly
reported as unresolved because no physical execution is inferred. An
unresolved elapsed commitment blocks revision activation and further releases;
the current phase has no physical execution-evidence entry path, so the block
remains until that evidence workflow exists. Superseded unreleased orders are
not commitments. The capacity snapshot and deterministic fingerprint are
persisted on the schedule, deducted from practical available capacity before
new work is placed, and rechecked during activation under the execution-run
lock. The independent schedule validator reconstructs released commitments
from order, event, operation and source-segment records, including source
lineage, segment workload reconciliation, and commercial pegging.

Capacity is currently hourly and aggregated by facility/work centre (machine)
and facility (direct labour). The schema has no individual machine-asset
identity, so this is not machine-by-machine assignment. Reports include gross
practical, carried-forward, newly scheduled and remaining hours by reporting
period and resource, deferred quantities, and unresolved elapsed commitments.
The release gate deliberately remains: revision 2+ production orders are
resource-blocked. A revised schedule is a capacity-aware planning projection,
not authorization or proof of operational feasibility.

### Part 3B SQLite integrity certification

The revision-2-and-later production-release gate remains active. A backend
capability policy still reports SQLite as not enabled and PostgreSQL and
unknown backends as uncertified; none is currently allowed to release orders
from a later revision. Release attempts include the backend-specific block
reason in the persisted order event and response. Part 3B's SQLite
certification assessment is PASS, but does not itself remove this gate; a
separately reviewed change is required.

The Part 3B corruption matrix is in
[`tests/test_execution_integrity_part3b.py`](../tests/test_execution_integrity_part3b.py).
It exercises revision activation history and predecessor lineage, commercial
commitment and pegging reconciliation, carried machine/labour load and
fingerprint reconstruction, operation segment and resource identity checks,
material reservation completeness and quantity, cancellation chronology,
superseded-order release blocking, elapsed commitments, idempotent generation,
and transaction rollback. Database unique constraints are asserted for
duplicate pegging, MRP commercial lines, operation segments, and inventory
reservation links. The existing independent schedule corruption test also
reconstructs machine overlap and pooled-labour over-allocation.

| Invariant | Independent validator or constraint | Regression test | Result |
|---|---|---|---|
| More than one active revision; invalid predecessor | `validate_production_execution` | `test_multiple_active_revision_events_are_detected`; `test_incorrect_predecessor_is_detected` | PASS |
| Missing/duplicate commercial commitments and pegging | Revision snapshot validation; pegging reconstruction; unique constraints | `test_missing_commercial_commitment_rejects_revision_activation`; `test_duplicate_commercial_commitment_is_rejected_by_database`; `test_missing_commercial_pegging_is_detected`; `test_duplicate_commercial_pegging_is_rejected_by_database` | PASS |
| Machine/labour commitment amounts and carried-forward allocations | `validate_schedule` reconstructs order segments and capacity periods | `test_corrupt_machine_and_labour_commitments_are_detected`; `test_corrupt_carried_forward_load_is_independently_reconstructed`; `test_duplicate_carried_forward_capacity_allocation_is_detected` | PASS |
| Missing/duplicate operation segments | Capacity projection reconciles segment workload; unique sequence constraint | `test_missing_operation_segment_invalidates_capacity_projection`; `test_duplicate_operation_segment_is_rejected_by_database` | PASS |
| Invalid facility/work-centre identity | Capacity projection source lineage and resource checks | `test_invalid_facility_and_work_centre_identities_are_detected`; `test_incorrect_work_centre_identity_is_detected` | PASS |
| Invalid or stale snapshot fingerprint | `validate_schedule` recomputes fingerprint and carried rows | `test_corrupt_capacity_totals_and_snapshot_fingerprint_are_detected`; snapshot race tests | PASS |
| Missing, duplicate, or excessive reservations | `validate_production_execution` reconciles linked and active quantities; unique reservation link | `test_missing_material_reservation_is_detected`; `test_duplicate_reservation_link_is_rejected_by_database`; `test_excessive_material_reservation_is_detected` | PASS |
| Cancellation chronology; release from superseded revision | `validate_production_execution` event/revision lineage | `test_invalid_production_cancellation_date_is_detected`; `test_invalid_release_from_superseded_revision_is_detected` | PASS |
| Elapsed released work retained as unresolved | Capacity projection plus independent schedule reconstruction | `test_elapsed_released_operations_are_not_assumed_complete`; `test_validator_detects_elapsed_commitment_marked_as_resolved` | PASS |
| Machine overlap and pooled labour over-allocation | Independent schedule validator | `tests/test_mrp.py::test_independent_schedule_validator_detects_persisted_corruption` | PASS |

The concurrency regression matrix also passed: competing activation;
activation versus release, production cancellation, commercial cancellation
and credit change; concurrent order generation; MRP and capacity snapshot
creation racing cancellation; explicit rollback and retry after SQLite writer
contention; and shared-stock reservation competition. Coverage is in the
corresponding `test_*` cases in `tests/test_execution_integrity_part3b.py`,
plus `tests/test_checkpoint_competition.py::test_competing_orders_share_stock`
and `tests/test_execution_plan_revision.py::test_revision_activation_serializes_with_released_order_cancellation`.

The Part 3B SQLite concurrency tests use separate SQLAlchemy sessions and
barrier-synchronized workers for competing activations, activation against
release/cancellation/credit changes, concurrent order generation, and MRP
and capacity snapshot creation against cancellation. Final database state and
snapshot freshness are checked. The pre-existing
[`tests/test_checkpoint_competition.py`](../tests/test_checkpoint_competition.py)
coverage independently tests shared-stock release competition. SQLite
transactions start with `BEGIN IMMEDIATE`; the execution-run writer lock
therefore serializes activation, release, cancellation, generation, MRP
snapshot creation, and capacity snapshot creation. Commercial changes acquire
the same execution-run lock before order and order-line writes. Inventory
reservation follows the execution and commercial locks. SQLite's configured
driver busy timeout can wait for a competing writer; the service does not
silently retry a failed transaction, so any surfaced lock error requires
retrying the complete operation.

### Part 4 revised-release assessment

Part 4 did not complete and the revision 2+ release gate was not removed. The
procurement-backed demonstration attempted initial MRP, purchase-order
generation, incremental dated goods receipts, and revised scheduling. In the
configured scenario, the scheduled production orders with material
requirements were dated before the relevant accepted receipts. Once receipts
made those requirements physically available, the corresponding operations
had elapsed; no not-yet-started, fully fundable order was available for safe
additional release. This is a chronology failure, not evidence that an elapsed
released operation completed.

The SQLite release capability therefore remains disabled despite the Part 3B
integrity certification. PostgreSQL and unknown backends remain uncertified
and disabled. No revised production release is authorized on any backend.
There is no positive additional-release reconciliation to report, and no
artificial completion, inventory adjustment, validator bypass, or
unsupported capacity adjustment was introduced. A future demonstration must
produce accepted receipts before eligible scheduled operations while replanning
before any existing released operation becomes overdue; if it cannot do so
without manufacturing execution evidence, the execution-evidence dependency
must be addressed first.

### Part 4R chronology and scheduler assessment

The original Part 4 failure was a scenario-chronology failure, not evidence
that physical release may use anticipated supply. MRP includes dated open-PO
and accepted-receipt supply in its projection, but the scheduler's material
classification is only `ready`, `conditional`, or `blocked`. A conditional
batch has no computed material-ready date and is scheduled from the planning
`as_of` date. This is a provisional planning allocation: the scheduler does
not defer it to each supplier's expected arrival date, nor does it allocate
anticipated receipts to individual batches. The release service separately
requires serviceable physical stock and creates reservations transactionally.
Thus expected supply can inform MRP and conditional scheduling, but cannot
authorize release; conditional plans may still be too early for their supply
chronology and can overstate how many competing batches can ultimately be
funded.

The focused Part 4R regression uses a representative fixture with initial MRP
and schedule dated **2026-03-31**, a **2026-06-30** horizon, and a procurement
receipt cutoff of **2026-05-15**. Sales orders in the traced batches were
accepted on **2026-01-05** and **2026-01-06**, requested for **2026-02-01**,
and credit-approved on **2026-03-31**. Requisitions were generated from
**2026-03-31** through **2026-04-05**; purchase lines were placed from
**2026-03-31**, with expected dates through **2026-05-04**. The supplier
workflow posted 112 accepted receipt events, totaling **54,382.704383** units,
with actual dates from **2026-04-13** through **2026-05-15**.

The initial release was **9.604980** units on **2026-03-31**. Its scheduled
outsourced WC1 operation ran **2026-03-31–2026-04-05**; its internal WC2 and
WC3 operations were planned for **2026-06-01**. Revised MRP, schedule and
revision activation were dated **2026-05-16**. A revision-2 order of
**9.604980** units was scheduled to start **2026-05-16** and finish
**2026-05-21**. Its commercial, physical-material and scheduled machine/labour
checks passed without creating reservations. However, the initial released
order's outsourced operation had already elapsed by the revision date and has
no execution evidence. The capacity snapshot reports no unresolved elapsed
machine/labour segment because it intentionally excludes outsourced
operations; that is not evidence that the supplier operation completed.
Consequently, the additional order is only a partial readiness candidate:
**zero quantity is fully eligible** under the conservative elapsed-operation
rule. The revision-2 release was not invoked; both the unresolved elapsed
operation and the SQLite backend gate remain blockers.

The test uses the scheduler's supported `DowntimeWindow` input for planned
facility/work-centre maintenance from **2026-03-31** through **2026-05-31**.
This explicit scenario assumption moves internal operations into future
periods; it does not edit capacity balances or bypass schedule validation.
It is not a change to the configured company assumptions and it does not
resolve the elapsed outsourced WC1 operation.

No scheduler defect was established. The scheduler clamps newly allocated
work to `max(as_of, material_ready_date)`, but conditional batches have no
material-ready date, so the resulting schedule can be provisional rather than
receipt-aware. Replanning can schedule new unreleased work from its future
effective date and capacity projection retains internal released commitments.
It does not move anticipated supply between batches or treat a receipt as
physical stock. In an earlier draft of the small fixture, the initial
stock-sizing helper rounded a countable BOM need to 21 units where the
generated batch required 22. The fixture now uses the configured
countable-item ceiling precision and posts initial operational stock through
the inventory receipt service before the initial MRP snapshot. This was a
test-fixture rounding mismatch, not an application balance defect or a
post-snapshot inventory change.

In the earlier full-scale Part 4 attempt, planning began on **2026-06-30** for
a **2026-09-30** horizon. Candidate supplier deliveries were dated around
**2026-07-14** and **2026-07-21**, while the relevant conditional batches had
already been scheduled before those arrivals. The earliest infeasible point
was the initial allocation of conditional work to periods preceding its
expected supply; after actual receipts, those planned operations had elapsed.
The smaller Part 4R fixture corrected this receipt-vs-new-operation
chronology, but still exposed the separately elapsed outsourced operation
described above.

At the time of the Part 4R assessment, the application had no immutable
operation-level execution evidence for internal or outsourced work. Phase
3C.6A now implements that evidence path for newly simulated runs: outsourced
steps link a supplier job, timestamped handoff/start/return, returned quantity,
and acceptance/rejection disposition; none is inferred from supplier dates.
The historical Part 4R fixture remains unchanged and unresolved. Do not remove
the revision-2+ gate based on the earlier partial-readiness result or on
evidence alone.

PostgreSQL remains a separate, unverified workstream. Its intended lock order
is execution-run rows in ascending ID order, sales-order rows, sales-order
lines, then inventory reservation/balance rows; SQLite tests do not establish
PostgreSQL row-locking or isolation guarantees. An opt-in migration harness is
available in [`tests/test_postgresql_opt_in.py`](../tests/test_postgresql_opt_in.py).
It requires an explicitly enabled DSN to a database whose name ends in
`_test`, verifies the `public` schema has no tables or views, runs migrations
inside a new random isolated schema, and removes only that schema afterward.
For example, after creating a dedicated empty database and installing the
optional driver:

```powershell
pip install -e ".[test,postgres]"
$env:ENTERPRISESIM_RUN_POSTGRES_TESTS = "1"
$env:ENTERPRISESIM_POSTGRES_TEST_DSN = "postgresql+psycopg://user:password@localhost/enterprisesim_part3b_test"
python -m pytest -m postgresql tests/test_postgresql_opt_in.py -q
Remove-Item Env:ENTERPRISESIM_RUN_POSTGRES_TESTS, Env:ENTERPRISESIM_POSTGRES_TEST_DSN
```

The harness is opt-in and was not run where PostgreSQL is unavailable. It
currently certifies only isolated migration upgrade/downgrade behavior, not
application concurrency or release safety.

### Phase 3C.6A operation-level execution evidence

`production_operation_execution_events` is an append-only, run-locked ledger
against the released production order, frozen operation, and originating plan
revision. `outsourced_processing_jobs` binds an outsourced operation to a
supplier and an external job reference; an optional purchase-order line is
accepted only when its supplier profile is explicitly an outsourced-processing
service. A normal material purchase receipt is never outsourced completion
evidence. The job relationship is traceability only: it does not dispatch,
transfer, receive, reserve, or value physical inventory.

The ledger distinguishes the following states. "Pending inspection" is a
derived quantity (`processed/returned output - accepted - rejected`), not an
assumption that a delivered or processed quantity is good.

| State | Evidence and transition |
|---|---|
| Released, not started | Derived from the existing date-only production-order release event. No operation timestamp or completion is inferred. |
| Started | Timestamped internal `started` event, or timestamped outsourced `handoff` linked to the supplier job. |
| Partially completed | Internal input progress with actual machine and direct-labour hours, or outsourced returned quantities; output remains pending until disposition. |
| Suspended | Timestamp and reason; ordinary progress/return is rejected until a later resume. |
| Completed | All frozen input is processed/handed off, expected output is returned/produced, and every output quantity is accepted or rejected. Rejected output is never accepted downstream. |
| Cancelled | Explicit operation cancellation preserves prior quantities and events; it does not make partial work complete or automatically release capacity. |

Timestamps are timezone-naive UTC, consistent with the existing SQLite/PostgreSQL
`DateTime` convention. The service rejects future evidence. Existing release
and order-cancellation events contain only dates, so no release/cancellation
time is fabricated: evidence must be on or after the release calendar date,
and any evidence on the cancellation date is conservatively rejected. For
events on the same operation with equal timestamps, the per-operation sequence
is authoritative; a downstream operation must have a strictly later timestamp
than its predecessor's completion because there is no cross-operation event
sequence. Historical reports apply a correction only from its effective timestamp.
Corrections append a reversal of the latest event and then require corrected
evidence to be appended; no event or supplier-job row is overwritten.

Only a full-batch transfer is supported. A downstream operation cannot start
until its immediate predecessor is completed and its accepted quantity exactly
matches the downstream frozen input quantity. Accepted and rejected quantities
are recorded at six-decimal precision in the explicit unit (`operation_units`
for internal work or the registered outsourced job unit). Actual resource
hours are evidence only, not a cost posting or an automatic capacity
adjustment.

The read-only `production-operation-execution-report` projects operation state
at a requested timestamp and reports planned/actual times, input/output
quantities, quality disposition, actual resource hours, elapsed unresolved
operations (including outsourced steps), and quantity/resource reconciliation.
It flags actual resource usage above the frozen planned envelope and exposes
machine/labour variances. It explicitly reports that inventory is not
reconciled and capacity is not automatically released. Released reservations,
production-order snapshots, schedule snapshots, and all prior planning revisions
remain unchanged.

The Part 4R fixture's historical outsourced operation remains unresolved:
the application does not fabricate evidence for that past run. A new
explicitly simulated run can record outsourced handoff, supplier processing,
return, inspection, and internal work. This establishes the minimum evidence
path but does not itself make revised release safe. The revision-2+ release
gate remains active on SQLite, PostgreSQL, and unknown backends until a later
execution-aware replanning phase integrates actual progress, remaining work,
resource reconciliation, and dated capacity continuity.

Reports expose the active revision and revision states as of the requested
date. Release, cancellation, and commercial credit changes cannot be
backdated across the latest activated revision; changes for a later revision
must be dated after its effective date. SQLite uses `BEGIN IMMEDIATE`;
PostgreSQL locks execution-run rows in ID order, then sales-order rows, then
sales-order-line rows before later inventory reservation/balance work. Revision
activation, release, cancellation, generation, commercial credit mutation,
and MRP/capacity snapshotting serialize on the same run. PostgreSQL behavior
assumes the database's default `READ COMMITTED` isolation; neither that
isolation nor stronger levels have been integration-tested.

Create a later revision schedule with
`schedule-production --execution-run <run-name>`. The command locks the
execution run while projecting the capacity snapshot and storing the revised
schedule. Activation rejects a changed commitment fingerprint.

## Frozen production inputs and material quantities

Each order retains its scheduled quantities, requested date, commercial
pegging, effective BOM snapshot, and scheduled routing snapshot. The BOM is
selected for the planned start date. For each BOM component:

```text
base requirement = scheduled planned-start quantity * BOM quantity per unit
gross requirement = base requirement / (1 - BOM scrap rate)
```

The scheduled planned-start quantity already accounts for routing yield, so
the BOM calculation does not apply route yield a second time. Countable items
are rounded up to whole units; fractional items are rounded up to the
inventory item's configured precision (or the configured default for
non-stocked service quantities). Requirements retain their unit and are never
summed across incompatible units. Unsupported service components and
outsourced processing are identified separately and are not reserved from
physical inventory.

## Release controls

The illustrative default configuration in
[`src/enterprisesim/data/execution.json`](../src/enterprisesim/data/execution.json)
uses earliest planned start and a 14-day release window. It permits allocation
from material storage, component storage, and production staging. These are
synthetic operating assumptions, not an approved factory policy.

Release assessment is dated and deterministic. Orders are considered by the
configured planned-start, due-date, or commercial-priority order, with
production-order reference as the final tie-breaker. An order is held from
release when:

- its scheduled start is past (replanning is required; release is not
  backdated), or it is outside the configured release window;
- a pegged order is not credit-approved as of release, has been cancelled
  beyond its outstanding quantity, or is subject to an effective customer
  credit restriction; or
- existing released commitments plus the proposed batch exceed a sales
  order line's remaining quantity after dated cancellations; or
- one or more BOM materials lack enough available physical stock at the
  correct facility and a permitted non-quarantine location.

Pending and held work does not reserve stock. Before release, the service
plans every physical component allocation and then reserves all components
and appends the release event in one database transaction. A shortage cannot
leave partial reservations. Reservations do not change physical quantities,
carrying value, or inventory movement history. Concurrent reservation requests
use the inventory service's balance-row locking.

Only a released, unstarted order can be explicitly cancelled. Cancellation
appends a dated event and releases all unused linked reservations atomically.
The lifecycle does not consume stock, record actual starts/completions, or
create WIP or finished goods. Any future reservation-to-issue or
reservation-to-receivables transition must preserve the existing event
history and avoid double counting.

## Tables and reporting

Migration `f864417c67bd` adds:

- `manufacturing_execution_runs`
- `production_orders`, `production_order_pegging`, and
  `production_order_operations`
- `production_material_requirements` and
  `production_material_reservations`
- `production_order_events` and `production_release_audits`

The validator recomputes effective BOM requirements, checks frozen routing
and commercial pegging against the source schedule, verifies reservation
scope and quantity against inventory reservation events, and verifies that
release audits show no physical stock, carrying-value, or movement-history
change. Reports are as-of-date projections and exclude future events.

The report lists excess released commitments for review when later customer
cancellations reduce outstanding demand. It does not automatically cancel an
already authorized production order. Release decisions and reservations share
one transaction. On SQLite, release and customer cancellation acquire a
database-wide write lock at transaction start; concurrent writers may wait or
receive a lock error and must retry the complete operation. PostgreSQL uses
row locks for the execution run and commercial lines, but has not been
integration-tested and no PostgreSQL concurrency guarantee is asserted.

The validator separately reconstructs each material quantity from the effective
BOM and frozen input, including scrap and the item's quantity precision, and
checks routing yield and reservation coverage. Unit conversions are not
implemented: differing BOM, material and inventory units are rejected rather
than converted. Historical excess commitments are reported as validation
violations requiring review.

## CLI workflow

These commands assume initialized company/manufacturing data and source
MRP/schedule runs already exist:

```powershell
enterprisesim validate-production-release-config
enterprisesim create-production-execution-run --run execution-A --schedule-run schedule-A
enterprisesim generate-production-orders --run execution-A
enterprisesim release-production-orders --run execution-A --as-of 2026-03-31
enterprisesim production-order-report --run execution-A --as-of 2026-03-31
enterprisesim plan-mrp --run mrp-B --order-run orders-A --credit-run credit-A --inventory-run inventory-A --execution-run execution-A --as-of 2026-04-01 --horizon 2026-04-30
enterprisesim schedule-production --run schedule-B --mrp-run mrp-B --as-of 2026-04-01 --horizon 2026-04-30
enterprisesim create-production-plan-revision --run execution-A --mrp-run mrp-B --schedule-run schedule-B --effective-date 2026-04-01
enterprisesim generate-production-orders --run execution-A
enterprisesim production-plan-revision-report --run execution-A --as-of 2026-04-01
enterprisesim validate-production-release --run execution-A --as-of 2026-04-01
enterprisesim batch-material-requirements --run execution-A --as-of 2026-03-31
enterprisesim blocked-production-orders --run execution-A --as-of 2026-03-31
enterprisesim production-material-reservations --run execution-A --as-of 2026-03-31
enterprisesim validate-production-release --run execution-A --as-of 2026-03-31
enterprisesim export-production-execution --run execution-A --as-of 2026-03-31 --output-prefix execution-A
enterprisesim register-outsourced-processing-job --run execution-A --order PO-00001-00000001 --operation-sequence 1 --supplier-id 7 --external-reference EXT-456 --authorized-input-quantity 25 --quantity-unit operation_units
enterprisesim record-outsourced-processing-event --run execution-A --order PO-00001-00000001 --operation-sequence 1 --event-type handoff --outsourced-job-reference EXT-456 --effective-at 2026-03-31T08:00:00 --quantity 25 --idempotency-key EXT-456-handoff
enterprisesim record-outsourced-processing-event --run execution-A --order PO-00001-00000001 --operation-sequence 1 --event-type supplier_started --outsourced-job-reference EXT-456 --effective-at 2026-03-31T09:00:00 --idempotency-key EXT-456-start
enterprisesim record-outsourced-processing-event --run execution-A --order PO-00001-00000001 --operation-sequence 1 --event-type returned --outsourced-job-reference EXT-456 --effective-at 2026-03-31T12:00:00 --quantity 25 --idempotency-key EXT-456-return
enterprisesim record-operation-quality-disposition --run execution-A --order PO-00001-00000001 --operation-sequence 1 --outsourced-job-reference EXT-456 --effective-at 2026-03-31T13:00:00 --quantity 25 --disposition accepted --idempotency-key EXT-456-inspection
enterprisesim production-operation-execution-report --run execution-A --as-of 2026-03-31T14:00:00
```

Internal operations use `record-production-operation-event` for start,
progress, suspension, resumption, completion, cancellation, and correction.
Internal progress requires `--quantity`, `--machine-hours`, and
`--labour-hours`; quality disposition is recorded through
`record-operation-quality-disposition`. All event commands require an
idempotency key and effective timestamp. Event timestamps use UTC without a
timezone suffix; timezone-aware input is rejected rather than silently
converted.

To evaluate a different release policy, create a distinct, compatible
inventory run with the same as-of stock and reservation snapshot, then pass
its `--inventory-run` key and a distinct execution run name. The A/B/C
demonstration requires three schedule branches and reports release/blocked
counts, reservations, validation results, and the procurement timing
limitation:

```powershell
enterprisesim run-production-release-demo --schedule-a schedule-A --schedule-b schedule-B --schedule-c schedule-C --as-of 2026-03-31
```

If later supplier receipts occur after the scheduled starts, process them only
on their actual dates and replan; do not backdate the release. No demonstration
output is revenue, production output, cost of goods sold, or an accounting
entry.

## Material custody and consumption evidence (Phase 3C.6B)

The append-only `production_material_events` ledger connects frozen production
requirements to the existing inventory movement and reservation ledgers.
`issue-production-material` issues only against that order's active reservation:
the physical stock movement and corresponding reservation release share one
transaction. The movement keeps the inventory service's weighted-average issue
valuation. Repeating an event with the same idempotency key and payload is a
replay; reusing the key with different values is rejected.

Consumption is an operational custody disposition, not a general-ledger
posting. Returns must be explicitly classified as serviceable or quarantined.
Serviceable returns become unreserved physical stock at the original reservation
location; quarantined returns go to a facility-scoped quality-quarantine
location. Both are received at the original issue's allocated carrying value,
not at a later weighted-average cost. Physical issue and return movements are
not reversed by changing history; they require a separate inventory correction.
Non-physical consumption/custody events may be reversed only while they are
the latest event and no unreversed operation evidence depends on them.

BOM lines may specify an optional `operation_sequence` using the source routing
sequence (for example 10/20/30). The mapping is frozen in the production order
snapshot and translated to its ordered execution operation. When mapped,
internal progress requires sufficient linked material consumption; an
outsourced operation handoff requires material already issued and transferred
to the matching registered supplier job. Record external material handoff
before the operation handoff. Supplier consumption and accepted/rejected
returns remain explicit custody events. Unmapped material remains visible in
batch-level reconciliation but does not support a claim that a particular
operation's material is reconciled.

`production-material-reconciliation-report` reports authorized and issued
quantities, remaining reservations, internal and outsourced custody, consumed
and returned material, quarantined/rejected quantities, and operational
carrying values. `validate-production-materials` independently reconciles
material events to physical inventory movements, reservation releases and
frozen BOM requirements. These operational values are not posted to the general
ledger. When an outsourced operation has accepted output, the report marks
the raw-material-to-finished-goods transformation unresolved because that
inventory transition is outside this phase. Cancellation is blocked after any
material event, including an issue, consumption, return or external-custody
transfer.

```powershell
enterprisesim issue-production-material --run execution-A --order PO-00001-00000001 --requirement-sequence 1 --quantity 12.500 --effective-at 2026-03-31T08:00:00 --idempotency-key MAT-ISSUE-001 --reason "issue to operation"
enterprisesim record-production-material-event --run execution-A --order PO-00001-00000001 --issue-event-id 101 --event-type consumed --quantity 6.250 --effective-at 2026-03-31T10:00:00 --idempotency-key MAT-CONSUMED-001 --reason "measured operation consumption"
enterprisesim production-material-reconciliation-report --run execution-A --as-of 2026-03-31 --order PO-00001-00000001
enterprisesim validate-production-materials --run execution-A --as-of 2026-03-31
```

Phase 3C.6B does not implement WIP valuation, material transformation or
finished-goods receipts, scrap/rework accounting, actual manufacturing cost
journals, supplier invoices, dispatch, customer invoicing, revenue recognition,
autonomous simulation progression, or a frontend. For outsourced processing,
the processor's raw-material custody is reported separately from accepted
operation output, and accepted output without a modeled finished-goods
movement is explicitly flagged as an unresolved transformation. No unsupported
raw-input-to-output transformation or finished goods inventory movement is
inferred. The revision-2+ production-release gate remains active, and
PostgreSQL remains uncertified. Synthetic schedules and release thresholds
are not validated manufacturing instructions.
