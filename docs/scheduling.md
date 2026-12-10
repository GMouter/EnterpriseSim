# Finite-capacity production scheduling

Phase 3C.4 adds an isolated scheduling projection over an existing MRP
snapshot. A schedule is planning data only: it does not create production
orders, reserve machines or materials operationally, consume inventory,
record output, fulfill customer orders, or post journals. Each policy,
capacity-sensitivity case, and source MRP branch has its own schedule run.

## Scheduling method

The scheduler expands each MRP planned-start quantity into physical batches
using the product's configured batch size. It pegs each batch's good output to
approved MRP order-line requirements in requested-date, order, and line order.
Routing operations are expanded in route order, with yield-adjusted input and
output quantities and predecessor links. Hybrid outsourced operations occupy
the configured synthetic calendar-day lead time but no internal machine or
labour capacity.

Three deterministic sequencing rules are available:

- `earliest_due_date`: due date, commercial priority, then stable batch ID.
- `commercial_priority`: priority, due date, then stable batch ID.
- `bottleneck_aware`: descending normalized machine load, then due date and
  priority. It is an illustrative dispatch rule, not a global optimizer.

Internal capacity is allocated in hourly slots over configured weekdays and
work-centre shift hours. Multiple daily shifts are treated as consecutive
from the configured start and cannot cross midnight; separate shift gaps are
not modeled. Work-centre theoretical machine hours are reduced by
its existing maintenance fraction, configured downtime, the manufacturing
design's practical-utilization factor, and an optional machine-availability
scenario multiplier. These reductions are applied once. Direct labour is
pooled by facility using seeded workforce weekly hours and normalized across
configured workdays and shift hours; facility-level additional hours can be
supplied for a sensitivity case. Existing staffing/master assumptions are
synthetic, not measured attendance or validated shift rosters.

Capacity slots and operation segments are persisted. The independent
`validate-production-schedule` check replays the persisted schedule against its
source MRP plans, manufacturing revision, route, batch yield and size, order
pegging, operation sequence and workloads, resource periods, configured
calendars, downtime, and outsourced-operation treatment. It reports explicit
violations and unsupported checks and returns a failing CLI exit status when
violations exist. If any operation in a batch cannot be placed inside the
horizon, the batch remains unscheduled and its tentative capacity allocations
are released. Other batches retain their own allocations.

For schedules associated with an execution run, previously released
production-order segments are projected into hourly work-centre machine and
facility direct-labour periods before new batches are allocated. Carried
commitments are deducted from practical capacity once; the manufacturing
practical-utilization factor is not applied a second time. A dated cancellation
frees that order's future slots from the cancellation date onward. Elapsed
released segments remain occupied and are identified as unresolved rather than
being treated as completed. The schedule stores the dated snapshot and
fingerprint used for allocation, and revision activation checks it again.
Reports distinguish gross practical, carried-forward, newly scheduled and
remaining hours and expose deferred production and unresolved elapsed
commitments. This is work-centre-level capacity: individual machine identities
are not modeled.

## Material readiness and cost semantics

Material status is derived from dated MRP material plans. `ready` means the
MRP snapshot reports no shortage/proposed replenishment before that bucket.
`conditional` means proposed replenishment is required; proposals are not
confirmed supply, so no material-ready date is asserted. `blocked` means the
MRP projection has a shortage with no proposed replenishment. Conditional
batches can have a capacity schedule for planning comparison, but this is not
authorization to release production. No materials are reserved or allocated.

The scheduling horizon must use the exact source MRP as-of date and cannot
extend beyond its horizon. Source MRP, credit, inventory, procurement,
commercial-run and manufacturing-revision identifiers are preserved. Future
procurement receipts not present in the MRP snapshot cannot be introduced by
scheduling.

MRP cost reporting treats frozen estimated standard cost as a **per-unit**
amount. Supported cost on outstanding orders is unit cost times outstanding
quantity. It separately reports carrying value of currently available
finished goods allocated by MRP, incremental standard cost for uncovered
manufacturing quantities, and commitments with unsupported unit cost. Standard
cost surplus is an indicative planning comparison, not recognized gross profit.
Carrying value and standard cost are intentionally not conflated.

Schedule reports reconcile planned starts and good output by SKU, report
finished-goods coverage by SKU, and show customer-order quantities, completion
dates, lateness and unresolved quantities. Capacity rollups include monthly
theoretical, maintenance, downtime, scheduled, practical, and remaining hours,
with setup and processing workload split by facility and work centre.
Outsourced processing is reported separately by SKU with planned quantities
and configured lead-time ranges. CSV export writes batch, operation, capacity
period, capacity rollup, SKU, and customer-order files.

Material readiness is not an independent physical availability proof. MRP
material requirements are aggregated by item, facility and week, not allocated
to individual production batches. The validator checks the source MRP material
status and flags this limitation; it cannot prove that two batches do not
double-allocate the same physical supply. `ready` and `conditional` are MRP
planning indicators only and must not be interpreted as physical release
authorization.

## Configuration and CLI

The default validated configuration is
`src/enterprisesim/data/scheduling.json`. It uses 60-minute periods, Monday
through Friday, a 07:00 local plant shift start, a five-calendar-day
outsourced lead assumption, and no configured downtime. Downtime timestamps
are timezone-naive local plant times and overlapping windows for one resource
are rejected. Resource overrides use seeded work-centre/facility codes.

```powershell
enterprisesim validate-scheduling-config
enterprisesim schedule-production --run schedule-edd --mrp-run mrp-q1 --as-of 2026-03-31 --horizon 2026-06-30 --policy earliest_due_date
enterprisesim schedule-production --run schedule-priority --mrp-run mrp-q1 --as-of 2026-03-31 --horizon 2026-06-30 --policy commercial_priority
enterprisesim schedule-production --run schedule-bottleneck --mrp-run mrp-q1 --as-of 2026-03-31 --horizon 2026-06-30 --policy bottleneck_aware
enterprisesim schedule-production --run schedule-revision-2 --mrp-run mrp-q1-revision-2 --as-of 2026-04-01 --horizon 2026-06-30 --execution-run execution-branch
enterprisesim compare-production-schedules --runs schedule-edd schedule-priority schedule-bottleneck
enterprisesim production-schedule-report --run schedule-edd
enterprisesim validate-production-schedule --run schedule-edd
enterprisesim export-production-schedule --run schedule-edd --output-prefix schedule-edd
enterprisesim run-scheduling-demo --mrp-run mrp-q1 --as-of 2026-03-31 --horizon 2026-06-30 --run-prefix phase3c4-schedule
enterprisesim run-scheduling-completion-demo --mrp-a mrp-a --mrp-b mrp-b --mrp-c mrp-c --post-receipt-mrp-run mrp-b-later --as-of 2026-03-31 --horizon 2026-06-30 --run-prefix phase3c4r-review
```

The matched demonstration creates the three dispatch policies and an 80%
machine-availability sensitivity run against one unchanged MRP snapshot.
When a later MRP snapshot already exists, include
`--post-receipt-mrp-run mrp-q1-later` to create a separate post-receipt
schedule. Policy comparison rejects runs with different source MRP snapshots
or planning dates. Names must be unused unless replaying identical inputs.

The completion demonstration uses separate matched A/B/C MRP inventory
scenarios, compares the three sequencing rules on B, and tests added machine
capacity at the identified utilization leader, a 20% direct-labour increase,
and 80% machine availability. It also reports a later as-of schedule against
dated procurement receipts. That later schedule has a shorter remaining
horizon and is explicitly not a matched-horizon comparison. Procurement
receipt quantities are grouped by material code and unit; different units are
never added together.

## Limitations

This is a deterministic heuristic, not a mixed-integer optimizer. It does not
model machine-specific skills, operator calendars, shift handovers, sequence-
dependent setup matrices, explicit maintenance calendars beyond configured
downtime, partial-batch production, external supplier capacity, confirmed
material reservations, work-in-process, rework, realized yields, or execution
actuals. Carried machine load is aggregated by work centre because no
individual machine-asset identity exists. Labour is a facility pool. The
legacy manufacturing maintenance
fraction and configured practical utilization are synthetic planning
assumptions. Calendar and resource assumptions need operational validation
before schedules can authorize production. Revision 2+ release remains blocked
pending Part 3 independent-validation and concurrency review.

No continuous procurement, production, payment, or inventory history bridges
the 2021 opening subledgers to 2026. Scheduling never treats the opening 2021
stock as available to the 2026 MRP run.
