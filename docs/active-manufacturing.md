# Active manufacturing design and synthetic standard costs

The hybrid design is explicitly selected with `activate-manufacturing`;
its default selection is hybrid. An unactivated database has no assumed active
design. Run `init-db`, `seed`, and `seed-manufacturing` first. Rerunning the
activation is idempotent. To select a different revision, use `--design original`
or a validated `--design-config` and/or `--cost-policy` and explicitly pass
`--replace`. Change the corresponding version whenever its content or master
inputs change. A version already recorded with different content or master
inputs is rejected. Original seed records are never rewritten.

The additive `manufacturing_revisions` table contains canonical validated JSON,
its SHA-256, selected design, combined version and a master-data SHA-256.
`manufacturing_selections` points to one revision per company. The master
fingerprint covers the company, divisions, products, sites, BOMs, referenced
materials, routes, work centres and workforce plans used by the calculations.
The resolver rejects a changed master dataset instead of silently substituting
it. Revision rows cannot be modified through the ORM; the resolver also checks
the payload hash. Historical revisions depend on the corresponding master data
remaining unchanged; this is change detection, not a full archival copy of
master rows. Restore matching master data or publish a new version if they
change. The fingerprint includes database IDs and is not a cross-database
identity. Concurrent edits of master data should be operationally controlled.

The previous `2026-11-25.1` comparison encoded outsourcing of WC1 in code.
Its legacy snapshots are interpreted with that same WC1 rule. Version
`2026-11-25.2` makes the outsourced centre explicit, retaining the GBP 95 per
upstream operation charge and the same route assumptions. No production
schedule, purchase or actual supplier contract is implied. Supplier capacity is
unconstrained. The previous hybrid results are reproduced to GBP 1 tolerance:
fixed reference mix GBP 70.802m and demand-capped revenue-maximizing mix
GBP 76.238m. The optimizer uses continuous units and hypothetical demand caps;
these results are not forecasts. The original and revised scenarios remain
available in `compare-manufacturing-designs`.

The old `manufacturing-feasibility`, `bom-cost`, `work-centre-capacity` and
master exports describe **original reference masters**, not the selected
design. In particular `ProductProfile.standard_cost` retains its old
independent-yield calculation and is not revalued. Do not use these legacy
values for active production planning. Future engines should use
`manufacturing.active.resolve(session, company_name)` and
`manufacturing.design_comparison.product_operations(...)` together with
`operation_inputs`, the selected design's `outsourced_centres` and
`outsourced_operation_units`. `StandardCostCalculator` uses these same
functions and validates the snapshot and master fingerprint on construction.
Its `calculate(sku)` output contains operation source, internal hours and
outsourced quantities per good unit; non-manufactured products explicitly
raise because their costs are not decomposed. `annual_report()` reports the
active design's optimization and payroll/cost allocations. Reconstruct the
calculator after changing configuration; do not retain it across updates.

## Cost policy

All amounts are synthetic GBP planning assumptions, not supplier quotes,
actual costs or externally validated engineering benchmarks:

* BOM materials are divided into raw materials (steel, aluminium, castings)
  and purchased components (all other categories, including packaging).
  Quantities include BOM scrap and cumulative route yield losses.
* Each outsourced operation is charged once per upstream unit, including its
  own and downstream yields. Its internal machine and labour hours are zero.
* Direct employee employer payroll per site is divided by practical direct
  labour hours (headcount times weekly hours times 46 weeks times 85%).
  Product labour uses attended hours plus setup once per batch, adjusted for
  cascading yields. Absorbed direct payroll and idle payroll sum to the
  complete direct payroll, not additional costs.
* The GBP 8 per internal machine hour rate covers variable operating inputs
  only; it excludes labour, fixed overhead and depreciation. The legacy
  GBP 25 rate is never included in the new cost.
* All indirect payroll is assumed to support manufacturing for this planning
  model. It is included once in the fixed manufacturing pool with a further
  GBP 1.2m of synthetic non-payroll, non-depreciation overhead. This broad
  allocation is unvalidated: some engineering, procurement or warehouse work
  may not qualify for inventory under UK-adopted IFRS.
* GBP 0.6m manufacturing depreciation is separate. Both fixed pools are
  allocated across all internal practical machine hours at normal capacity,
  assumed 100% of practical capacity; this includes retained idle WC1
  machines. The report identifies under- or over-absorption. This is a fixed
  standard rate; accounting treatment of abnormal under/over-absorption and
  actual normal capacity requires a future period-end policy.
* Administrative payroll and GBP 2m other assumed selling/admin costs are
  excluded from inventory standards. No additional admin payroll is included
  in that GBP 2m.

Per-unit calculations carry Decimal precision without rounding until consumers
choose a reporting/transaction rounding policy. Underlying route optimization is
floating point, so these are planning estimates, not ledger postings. Annual
cost totals multiply unrounded unit standards by the continuous optimized
volumes; some products are resale/services and lack reliable component costs.
The unused direct payroll, unabsorbed overhead and depreciation are separate
from absorbed unit costs, not added a second time. Gross margin and EBITDA are
intentionally null: resale/service and other company costs remain unsupported.
No opening journal, receivables, assets or actual manufacturing costs change.
Machinery replacement assumptions do not establish the composition of GBP 21m
opening PP&E or whether acquisition financing exists.

## Commands

```powershell
enterprisesim init-db
enterprisesim seed
enterprisesim seed-manufacturing
enterprisesim activate-manufacturing
enterprisesim active-manufacturing
enterprisesim active-manufacturing-report
enterprisesim standard-cost --sku SKU-001
enterprisesim compare-manufacturing-designs
enterprisesim opening-balance-sheet
python -m alembic check
python -m pytest -q
```
