# Customer demand planning

This module creates **purchase requests**, not accepted orders, revenue,
inventory movements or journals. Values use existing GBP reference prices and
are neither sales forecasts nor commitments. Demand is unconstrained by
manufacturing capacity or customer credit.

## Reference allocation

The existing customer demand weights fix each customer's share of the GBP 80m
annual total; their regional totals must match the configured 45% UK, 35%
Europe and 20% North America. Each division target is split equally by revenue
among its active SKUs. Product regional exposure then fixes each SKU's
regional revenue. The region-product totals must equal the corresponding
regional target. Conflicts are rejected rather than silently rebalanced.

Within each region, iterative proportional fitting allocates the customer and
product margins. Initial affinities multiply customer weight by 3 for the
customer's preferred division and by 1 otherwise. A zero regional product
exposure is a structural zero. The current master data contains no explicit
customer-product eligibility table: all products with positive regional
exposure are considered eligible; preference is an affinity, not an exclusive
relationship. This is a material modelling assumption, not a finding about real
customers. Empty or incompatible margins fail explicitly.

## Monthly demand and requests

For customer `c`, product `p`, month `t` and region `r`, expected units are

`E = (annual_reference_GBP / reference_price_GBP) * (season_t / sum(season)) * (demand_index_r,t / 100) ** (customer_sensitivity * product_sensitivity)`.

The default seasonality is uniform; custom nonnegative seasonal factors are
normalised over twelve months. At index 100, annual expected quantity equals
reference quantity. Demand indices are monthly levels, not annual rates.
There is no pricing elasticity. Only observations with observation and release
dates on or before the first day of the simulated month are accepted; missing
indices fail. Synthetic scenario observations have no release date and are
treated as assumed model conditions on their simulated date, not real data.

For expected units `E` and configured geometric mean request size `m >= 1`,
the arrival count is Poisson(`E / m`); each arrival has an independent geometric
quantity on 1, 2, ... with mean `m`. Consequently the unconditional expected
quantity is `E`, while the geometric tail permits occasional larger requests.
Defaults are 8 manufactured units, 3 resale units and 1.5 services; SKU-specific
means can override them in the validated JSON. Request dates are uniform within
the month and requested delivery uses the product's planning lead time.

Streams are keyed by SHA-256 of demand model version, seed, customer code,
SKU, month and purpose. A shared uniform transformed by the Poisson inverse
CDF couples arrivals across scenarios; separately keyed size and date streams
preserve the prefix of individual requests. This gives common random numbers
without changing unrelated customer-product streams. Changing the reference
allocation can nevertheless change a given pair's expected count.

## Runs and controls

Each persisted company run records its economic run, selected manufacturing
revision/version/hash, customer and manufacturing master fingerprints,
configuration JSON/hash, economic input fingerprint, dates, seed and status.
Expected demand and requests are keyed by run. A complete run is inserted
atomically; duplicate names fail. Reports recheck the inputs and explicitly
reject changed masters, economic observations or snapshot contents rather
than claiming historical reproducibility. Snapshots do not archive historical
master rows. Economic run inputs are fingerprinted for the requested period,
including observation/release provenance and the stored model configuration.

Reports are monthly by SKU, division, customer, region or facility. A sum of
quantities across products with unlike units has no physical interpretation;
use product summaries or indicative GBP values instead. CSV export contains
run, request, customer and product keys and unit. Expected and realised
reference values are distinguished. The paired ensemble holds two already
generated, same-seed economic paths fixed while varying purchase-request
seeds; it measures demand-process variability conditional on those paths, not
uncertainty across economic seeds.

## Commands

```powershell
enterprisesim init-db
enterprisesim reference-demand --output reference-demand.csv
enterprisesim validate-reference-demand
enterprisesim simulate-economics --scenario baseline --run my-baseline --seed 42
enterprisesim simulate-economics --scenario severe_recession --run my-recession --seed 42
enterprisesim simulate-demand --economic-run my-baseline --run my-demand --start 2026-01-01 --end 2026-03-31 --seed 42
enterprisesim demand-summary --run my-demand --by division
enterprisesim export-demand --run my-demand --output purchase-requests.csv
enterprisesim compare-demand --baseline my-baseline --other my-recession --start 2026-01-01 --end 2026-03-31 --count 30
```

For all commands, seed company and manufacturing masters and explicitly
activate a manufacturing revision first. `reference-demand` generates an
on-demand profile CSV; it does not overwrite master data or persist a second
source of truth. Runs require complete calendar months, and duplicate run names
are rejected. Default assumptions are in
[demand.json](../src/enterprisesim/data/demand.json); `--demand-config` accepts
a validated alternative. Annual growth or empirical calibration is not
implied by the reference targets.
