# Quotations and conversion

Quotations are simulated offers in response to purchase requests, not accepted
sales orders, recognised revenue or accounting profit. A quotation run points to
one company demand run and one pricing run; each pricing proposal is represented
exactly once either by a quotation or by an unquoted opportunity with an explicit
reason. Quotation identifiers are unique **within a quotation run**; use the
run name plus quotation reference as the global key. The snapshot retains request,
proposal, customer, product, prices, cost, requested delivery and pricing-policy
hash. The run fingerprints the complete pricing proposals and their validated
upstream inputs; altered inputs are rejected rather than silently reused.

## Model

All parameters are synthetic and not empirically calibrated. At issue:

`logit(p) = intercept + customer_propensity + relationship_by_size
            - price_coefficient * customer_price_sensitivity * product_price_sensitivity
              * ln(offered_GBP_unit / competitor_GBP_unit)
            - lead_time_coefficient * max(0, offered_lead - competitor_lead) / competitor_lead`.

The default intercept is 0.4, price coefficient 3, relationship effects are
0/0.1/0.2 for small/medium/large, competitor lead is 30 days and the lead
coefficient is 0.25. Existing customer and product price sensitivities multiply
the coefficient; it is a logistic coefficient, **not demand elasticity**.
Request generation uses economic demand sensitivity, not this price effect.
Customer propensity defaults to zero and can be configured by customer code.

The competitor benchmark is request reference GBP price times the configured
market price index / 100 and independent configured regional factors. The
default freight index is a synthetic market proxy. It uses only an observation
and release available on the issue date, never the management override.
The offered transaction price is converted to GBP using the pricing proposal's
run-scoped FX convention before comparison. This is not real competitor data.
Delivery lead is a static product planning assumption, not a capacity promise.

## Lifecycle and time

Generation creates open offers dated on each request date. The expiry date is
inclusive; expiration occurs the following day. A conversion seed chooses a
decision draw and a response delay from the customer-size-specific uniform
discrete list in [quotation.json](../src/enterprisesim/data/quotation.json).
A response on or before expiry and the run horizon is accepted if the draw is
below the issue-date probability, otherwise rejected. If no timely response
occurs, expiration is recorded only when the day after expiry is within the
horizon; otherwise the quotation remains open. Withdrawals are allowed before
conversion, only while open, with an explicit date and reason. A single terminal
event prevents invalid subsequent transitions.

`quotation-summary` and export require an as-of date no later than the horizon.
They show only issued opportunities and events on or before that date; future
response draws and delays are withheld. Generating quotations alone does not
simulate responses or expiry; run `simulate-quotations` before interpreting
later as-of outcomes. Outcomes are committed atomically. Once conversion is
simulated, a different seed needs another quotation run.

Decision and timing streams are keyed by seed and stable purchase-request
reference, not the pricing policy. The strategy comparison checks common
request population, horizon and quotation configuration and requires at least
30 paired seeds. It holds the single demand and economic path fixed and reports
mean and 5th/50th/95th percentiles over conversion uncertainty. Expected
acceptances and values include only the probability of responding by both
expiry and horizon. Accepted standard-cost surplus covers only quotations with
available synthetic costs and is not accounting profit. Reported overall
realised acceptance rate divides accepted count by all issued quotations,
including those open or expired.

## CLI and export

```powershell
enterprisesim validate-quotations
enterprisesim generate-quotations --pricing-run phase3b2-reference --run my-quotes --horizon 2026-04-30
enterprisesim simulate-quotations --run my-quotes --seed 42
enterprisesim quotation-summary --run my-quotes --as-of 2026-04-30
enterprisesim export-quotations --run my-quotes --as-of 2026-04-30 --output quotations.csv
enterprisesim compare-quotation-strategies --runs quote-minus10 quote-minus5 quote-reference quote-plus5 quote-plus10 quote-plus15 --count 30
```

`withdraw-quotation` accepts `--run`, `--quotation`, `--date` and `--reason`
before conversion. Each CSV row includes quotation run and reference, purchase
request reference, pricing run and proposal ID, customer, SKU, dates, currency,
prices, cost, probability, visible status and event information. Unquoted
opportunities appear as rows with status `unquoted` and a reason; quotation
fields are blank. Use separate unique run names when repeating commands.
