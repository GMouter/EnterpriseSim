# Indicative pricing

The pricing engine evaluates existing purchase requests; proposals are not
quotations, sales, accounting COGS or forecasts. It neither mutates demand
records nor creates journals. Pricing runs store the validated configuration
version and SHA-256, demand run, and fingerprint of the complete request
dataset, relevant economic run observations and provenance, and demand
fingerprints. Reporting checks the original input fingerprints and requires
the demand run's manufacturing revision still to be active. A changed master,
economic observation, request, or active revision is an explicit error. The
fingerprint detects changes rather than archiving old data. The proposal JSON
is a snapshot of exact decimal strings; DB administrators must protect it
against direct modification.

## Precedence and equations

The product policy overrides the default policy. For the request date, a
specific-SKU management override takes precedence over a wildcard override;
overlapping overrides for the same key are rejected. The selected management
percentage adjusts the policy price, then the regional percentage adjusts
that result. The gross list price is rounded to pence, customer and highest
applicable volume discounts are added, and net price is rounded to pence.
Combined discounts above the configured maximum are rejected, not silently
capped. Prices that round to zero or negative fail.

* Reference: original reference GBP price.
* Market: reference price times the configured price-level index / 100.
* Cost-plus: indexed standard cost times `(1 + markup)`.
* Partial pass-through: reference price plus configured fraction of the
  change in standard cost.
* Target margin: indexed standard cost divided by `(1 - target margin)`.

The chosen market index is a synthetic proxy, not a measured market price.
Each alternative is independently applied to unchanged request quantities.
The adjustment fields disclose changes from the original reference. An
override is a percentage, not an absolute price. The target is a pre-discount
GBP list target; discounts, local-currency prices, FX and rounding can change
the eventual margin. Margin exceptions are flagged rather than rejecting a
request.

## Indicative costs and economic inputs

The manufacturing standard-cost interface supplies cost components. For this
synthetic scenario, raw materials and outsourced processing each use the steel
index, purchased components use electronics, and variable machine cost uses
electricity. This is a coarse assumption, not a BOM-level cost index; it can
misrepresent aluminium, packaging and non-electronic components. Direct labour,
fixed overhead and depreciation are held at their reference values because no
appropriate wage or fixed-overhead level index exists. Annual inflation rates
are **not** treated as monthly multipliers. Each level index is divided by its
2021-01 initial level of 100, with the synthetic standard cost assumed to be on
that base; there is no inflation multiplication on top of that adjustment.
The resulting estimate is labelled `synthetic_partial_indexation`, not actual
cost. Resale and service cost breakdowns are unavailable; cost-dependent
methods return an unpriced proposal for these requests. Reference and market
methods can price them but report margin as unavailable. Totals for policies
with unpriced requests are partial and must not be compared as full totals.

Each economic observation must have an observation date and release date on
or before the request date. A missing release date is accepted only for
synthetic model output. The latest eligible observation in the run is used;
missing FX or index observations cause the run to fail atomically. There is no
automatic stale-data limit.

## Currency and rounding

GBP/EUR and GBP/USD are EUR or USD per GBP. The customer's transaction
currency controls the rate: GBP uses 1, EUR and USD use their run-scoped rates.
GBP net unit prices convert to currency and round to two decimal places using
half-up rounding; currency total equals rounded unit price times quantity.
Indicative GBP totals convert the transaction total back and round to pence.
The report also retains the GBP-equivalent unit price, rate, observation date
and original GBP reference. Local-reference configuration specifies a fixed
EUR or USD reference per SKU: it is multiplied by the same net/reference ratio
as the GBP policy, then converted back to GBP at the current run rate. This
preserves local base pricing while allowing configured policy adjustments;
it is not FX revaluation or settlement.

## Diagnostics and commands

Controlled sensitivity reports constant regional indices 100, 95, 90 and 80,
and per-region monthly paths and means for 3, 12 and 24 months. It does not
change demand coefficients. Values are neutral-reference potential, not
accepted sales.

```powershell
enterprisesim init-db
enterprisesim validate-pricing
enterprisesim price-demand --demand-run phase3b1-baseline-2026q1 --run my-reference
enterprisesim price-demand --demand-run phase3b1-baseline-2026q1 --run my-increase --pricing-config src\enterprisesim\data\pricing_increase.json
enterprisesim price-demand --demand-run phase3b1-baseline-2026q1 --run my-pass --pricing-config src\enterprisesim\data\pricing_pass_through.json
enterprisesim price-demand --demand-run phase3b1-baseline-2026q1 --run my-target --pricing-config src\enterprisesim\data\pricing_target.json
enterprisesim compare-pricing --runs my-reference my-increase my-pass my-target
enterprisesim pricing-summary --run my-reference --by division
enterprisesim pricing-summary --run my-reference --by product
enterprisesim pricing-summary --run my-reference --by region
enterprisesim pricing-summary --run my-reference --by currency
enterprisesim export-pricing --run my-reference --output proposals.csv
enterprisesim demand-sensitivity --baseline phase2-baseline --recession phase2-recession
python -m pytest -q
python -m alembic check
```

Default assumptions and example alternatives are synthetic; their version and
content hash are stored per run. Use unique run names. Weighted margins apply
only to costed requests, not the entire company. Percentage price changes are
weighted by the original reference value of priced requests. Reported discount
value is calculated on the GBP list-price basis before FX conversion.
