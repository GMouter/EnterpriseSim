# Manufacturing remediation comparison

This comparison is non-activating; the hybrid design may now be explicitly
selected separately, as described in [active manufacturing](active-manufacturing.md).
All alternative engineering,
outsourcing and capital assumptions are synthetic hypotheses, not benchmarked
engineering or supplier quotations. Existing master data, opening journals
and receivables are never overwritten by these commands.

## Investigation

Each of the six legacy centres was seeded with four machines, two shifts of
7.5 hours, 240 days and 10% maintenance. The old audit then applied 85%
practical utilisation, giving 11,016 hours per centre. Every manufactured
product was assigned the same three operations, each with two machine hours,
two labour hours, one setup hour per ten units and 98% yield. Consequently
identical work-centre loads inside a site were a direct result of uniform
input data, not duplicated aggregation. Setup is charged once per batch per
operation; maintenance and practical utilisation are each applied once.
The coincident machine and labour requirements were seeded assumptions, not
proof that all machine operations require full-time attendance.

There was a calculation limitation: the original audit applied each
operation's yield separately rather than accounting for downstream losses.
The corrected audit computes hours for operation `i` as
`good_units * (unit_hours + setup_hours / batch_size) / product(yields[i:])`.
Materials are assumed consumed before the first operation and require
`good_units * BOM_quantity / ((1 - scrap) * product(all yields))`. These are
planning approximations, not measured yields. Existing product standard costs
retain their original per-operation-yield convention; they are not silently
revalued and must not be confused with the corrected requirements.

## Design and optimization

[manufacturing_designs.json](../src/enterprisesim/data/manufacturing_designs.json)
is a validated versioned scenario file. Use `--design-config` to compare a
separate file. The output includes its SHA-256 hash; comparison does not
activate it or update seeded data. Activation stores an immutable snapshot and
fingerprints the reference masters. Change the version when publishing different
assumptions or updating those masters.

* **Original** reads current BOMs, routes, prices, capacity and workforce.
* **Revised** substitutes division-level routing hypotheses and differentiated
  machine counts. Precision work uses machining and test; controls use
  assembly and test. Machine time and attended labour time differ. Setup is
  conservatively charged to both.
* **Hybrid** uses revised routes but buys the WC1 operation externally, retaining
  assembly and/or test. The indicative charge is GBP 95 per upstream operation,
  adjusted for yield. External capacity and supplier quality are not constrained.

Within each division, product revenue allocations remain equal and each
SKU's reference units are its allocated target revenue divided by the seeded
price. The fixed-mix result scales all reference units by the tightest resource.
The continuous linear program maximises **revenue**, not profit, subject to
machine and site-wide direct-labour capacity, per-SKU reference demand caps,
and each division's share of revenue being 50% to 150% of its target share.
It does not forecast demand or establish that the mix can actually be sold.
No additional workforce is assumed. The division-share settings, utilisation,
working weeks, routes, machines and outsourcing assumptions are configurable.

The comparison exposes required/available hours and optimized volumes by SKU
and revenues by division. Workforce input is pooled per factory, not separately
constrained by skills. It does not yet output individual component quantities,
separate product-specific route overrides, or contribution-maximising mixes.
Material prices, product prices, BOMs, staffing, shifts and maintenance still
come from the existing database and are fingerprinted, not copied into the
scenario file. Changes require explicit activation of a new version.

## Cost and capital interpretation

Costs are totals at the revenue-maximizing mix. Direct materials are steel,
aluminium and castings; other BOM categories are treated as purchased
components. Non-manufactured product standard cost is reported separately
because its composition is unknown. The output reports external processing,
machine-rate charges and total employer payroll by labour type separately.
Existing GBP 25/hour machine rate is **not sufficiently decomposed** to prove
it excludes direct labour, depreciation or fixed overhead. Do not sum it with
payroll to claim gross profit or EBITDA. The comparison retains its original
outputs. A separate [synthetic active cost policy](active-manufacturing.md)
now defines indirect labour allocation, normal-capacity overhead absorption,
variable machine costs and depreciation. Gross margin and EBITDA remain null
because other costs remain unsupported.

Capital estimates multiply assumed machine counts by a synthetic replacement
price of GBP 200,000 per machine. Incremental acquisition only counts increases
over current machine count, without disposals, installation, tooling, financing,
lead times, or building changes. Replacement value is **not** the GBP 21m
opening PP&E net book value. Gross historical cost, accumulated depreciation,
building values and asset useful lives are unknown; the ability to support any
design with the current asset base cannot be established.

## Receivables

`compare-receivables-health` reports the unmodified current reference and
aggregate healthy, normal and distressed alternatives from
[receivables_health.json](../src/enterprisesim/data/receivables_health.json).
Age fractions are exact aggregate amounts; exposures are allocated by demand
weight or credit limit, with largest-remainder pence rounding. These previews
do not create customer-level ageing rows or replace the current dataset.

The reference ageing arose from synthetic October–December 2020 invoice dates
with 30–60 day terms, not an observed payment history. About two-thirds is
overdue by value because many dates plus terms precede 1 January. Nine exceed
limits because receivables were weighted by demand independently of limits.
No payments or accounting entries are simulated.

## Commands

```powershell
enterprisesim manufacturing-feasibility
enterprisesim compare-manufacturing-designs
enterprisesim compare-receivables-health
enterprisesim reconcile-opening-receivables
python -m pytest -q
python -m alembic check
```

Hybrid is now the default explicit activation choice; its achievable revenue,
outside capacity, economic costs and asset funding remain unverified.
