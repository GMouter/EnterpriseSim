# Material requirements planning

Phase 3C.3 adds a dated, run-scoped MRP planning layer over the existing
sales-order, credit, manufacturing, inventory, and procurement foundations.
MRP creates planning snapshots and optional purchase requisitions; it does not
execute production or issue materials.

## Planning method and temporal rules

An MRP run links one sales-order run, its matching credit run, one non-opening
inventory branch, the active manufacturing revision used by the commercial
simulation, and optionally a procurement run attached to that inventory
branch. Planning is read-only with respect to the source demand, quotations,
orders, credit decisions, and opening accounting data.

At the requested as-of date, the planner selects the latest credit decision per
order dated on or before that date. Orders created later, decisions dated later,
and order cancellations dated later are excluded. Remaining quantities are
planned only when their requested delivery dates fall within the planning
horizon. Credit-pending, held, rejected, and risk/restriction-review-required
commitments remain visible but are not released into production requirements.
Approved commitments requiring review are explicitly distinguished from
normally eligible approved orders.

Demand is ordered by need date, order creation date, order reference, then line
identifier. This deterministic order allocates available finished stock once
across commitments; it is not duplicated against multiple orders. Approved
manufactured demand is netted against dated available finished goods before
production planning. Resale shortages are reported but not requisitioned because
the current purchasing requisition boundary requires physical material items.
Service products do not create stock requirements.

When explicitly given `--execution-run`, MRP also snapshots released production
pegging from that execution branch as of the planning date. The execution run
must use the same inventory, sales-order, credit and manufacturing lineage.
The read-only `production_commitments` interface includes dated production
cancellations and customer cancellations, including fully cancelled lines.
MRP subtracts the eligible part of released production before allocating
finished goods; released quantities above outstanding demand are reported
separately for review, not cancelled or resized. The snapshot is retained in
`mrp_commitment_snapshots`, included in the input fingerprint and returned by
MRP reports. Omitting the option preserves the original planning behavior.
Inventory availability already excludes active reservations; committed
production's reserved materials are not deducted a second time.

This is a planning input, not a production revision transition. A new
execution run still cannot share the same inventory branch. Existing released
orders also occupy capacity, which this MRP input does not reserve in a new
schedule. On SQLite, the opt-in planning transaction serializes writers.
PostgreSQL concurrency has not been integration-tested.

Manufactured requirements use effective BOMs and active routing yields. Start
quantities round up to each product's configured manufacturing batch size.
Material gross requirements include BOM scrap using `gross = starts * BOM
quantity / (1 - scrap rate)`. Routing hours, lead dates, and outsourced service
units are indicative requirements, not a feasible or capacity-leveled schedule.
Per-unit frozen estimated standard cost is extended by remaining order
quantity, matching commercial backlog reports. MRP separately reports existing
inventory carrying value allocated to orders, incremental planned manufacturing
standard cost, and unsupported cost exposure; these measures are not
interchangeable.
Weekly buckets start Monday. Configured safety stock, minimum quantities,
order increments, critical-material multipliers, and lead times are illustrative
synthetic planning assumptions; they do not amend manufacturing standards or
inventory carrying costs.

Inventory availability is read from the selected branch as of the planning
date. When a procurement run is supplied, accepted receipts already posted by
that date are in inventory and are excluded from future supply; posted receipt
quantities are subtracted from their PO lines before the still-open ordered
quantity is considered. Unposted accepted receipt quantities and outstanding
PO quantities are included only at their expected dates within the horizon.
The inventory branch remains the authority for physical balances. No stock is
reserved by MRP, and no movement or journal is posted during planning.

The planner rejects the canonical `opening-2021` inventory run for 2026
activity. There is no intervening stock continuity: create an isolated
operational or demonstration inventory branch dated for the planning period.
MRP snapshots are immutable and fingerprint their source runs, dated decisions,
available inventory, procurement supply, manufacturing revision, and policy.
Use a new run name when inputs change.

## Requisition release

`release-mrp-requisitions` sends positive material proposals through the
existing procurement requisition service. It requires the procurement run to
use the exact inventory branch linked to the MRP run. Requisition creation and
MRP release records share one transaction; each material plan can be released
once, with a unique source reference. Replaying a successful release is
idempotent. Release does not select suppliers, place orders, reserve stock, or
create a purchase receipt; those remain procurement lifecycle actions.

## Matched A/B/C demonstration

The reference demonstration reads the Phase 3B.6 baseline order and credit
runs, whose 31 March 2026 approved outstanding backlog is GBP 4,475,517.72.
It evaluates zero, constrained (35%), and higher (70%) explicitly synthetic
stock branches against the same source backlog and procurement/economic path.
The constrained branch releases material proposals, selects suppliers, places
orders, simulates deliveries, and posts received stock into that branch before
creating a later MRP snapshot. This demonstrates dated supply netting without
changing the 2021 opening subledger. The later plan is a planning requirement,
not a production commitment or sales forecast. No policy is automatically
selected.

The indicative standard-cost surplus is the approved commitment less the
supported order-line standard cost, only where that cost is available. It is
not gross profit, revenue, or a realized margin. Customer concentration is
computed from approved backlog. All quantities are reported by item unit; unlike
units are never combined into a total.

## CLI

Commands below assume company and manufacturing masters are seeded, the hybrid
manufacturing revision is active, and the named economic, order, and credit runs
exist. Use unused names for new branches:

```powershell
enterprisesim validate-mrp-config
enterprisesim create-inventory-run --run mrp-empty-stock --start 2026-01-01 --end 2026-06-30
enterprisesim plan-mrp --run mrp-q1 --order-run phase3b6-demo-orders-base --credit-run phase3b6-demo-credit-base --inventory-run mrp-empty-stock --as-of 2026-03-31 --horizon 2026-06-30
enterprisesim mrp-report --run mrp-q1
enterprisesim export-mrp --run mrp-q1 --output-prefix mrp-q1
```

For an existing execution branch, add `--execution-run execution-A` to
`plan-mrp` and use the exact inventory, order and credit runs of that branch.

For matched synthetic stock and procurement scenarios, the Phase 3B.6 reference
database must also contain `phase3b6-demo-economics`:

```powershell
enterprisesim run-mrp-demo --order-run phase3b6-demo-orders-base --credit-run phase3b6-demo-credit-base --economic-run phase3b6-demo-economics --as-of 2026-03-31 --horizon 2026-06-30 --run-prefix phase3c3-mrp-demo
enterprisesim compare-mrp-runs --runs phase3c3-mrp-demo-A phase3c3-mrp-demo-B phase3c3-mrp-demo-C
enterprisesim mrp-report --run phase3c3-mrp-demo-B-later
```

Names and run-prefixes must be unused unless replaying the complete
demonstration. The demonstration checks that the linked reference order and
credit runs match and that the approved backlog reconciles to the source
population.

## Limits and future interfaces

MRP does not model production orders, material issue, yield realization,
quality release, inventory reservation, dispatch, invoicing, or accounting.
Finite-capacity planning is implemented separately over immutable MRP snapshots;
see [finite-capacity scheduling](scheduling.md). The synthetic
stock factors, safety stock, lot sizing, lead times, and supplier outcomes are
not calibrated forecasts. Continuous procurement, production, and inventory
history is required before planning can safely treat stock from an earlier
period as available. PostgreSQL compatibility is designed but not verified
against a live server.
