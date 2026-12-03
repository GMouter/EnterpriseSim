# Sales orders and backlog

Sales orders are a separate, run-scoped snapshot of accepted quotations. They
are not sales revenue, recognised income, invoices, accounting profit or
accounting journals. Generation never modifies a purchase request, pricing
proposal, quotation or opening balance.

## Lineage and run controls

Each order header links to its order run, quotation, quotation run and company
simulation run. Its line retains the quotation, proposal, request and product
identifiers. The unique `(order_run, quotation)` key prevents duplicate order
creation inside a run while allowing separate order runs from alternative
quotation strategies.

Order generation uses only accepted quotation events dated on or before the
requested cutoff. The order date is the acceptance date. It copies transaction
prices, amounts, currency, indicative GBP value, FX rate and observation date,
per-unit estimated standard cost, requested delivery date and quotation
lineage; it does not reprice. The FX quotation convention is transaction-currency units per GBP.
GBP values are frozen at order creation and are not subsequently revalued.
Payment days come from the existing customer profile.

Runs retain configuration, quotation-input and manufacturing fingerprints.
Changes to source proposals, accepted quotations, demand inputs or active
manufacturing masters invalidate the run rather than being silently reused.
Repeating an identical generation command with the same run name returns the
existing order count and value; a conflicting replay is rejected.

## Lifecycle and delivery dates

New orders start with commercial status `open`, credit status
`pending_approval`, and fulfilment status `unfulfilled`. Credit changes are
explicit dated events and do not imply production release or fulfilment.
Cancellation is an explicit dated line event with quantity and reason. A line's
outstanding quantity is `ordered - cancelled - fulfilled`; fulfilled quantity
is currently always zero because fulfilment is outside this phase. Full line
cancellation yields derived commercial status `cancelled`; partial
cancellation leaves it `open`.

The requested date is copied from the original request. The indicative planned
date is acceptance date plus the quotation's indicative lead days. It is not a
capacity-confirmed commitment. The schema reserves distinct fulfilment states
for future phases but creates no fulfilment events or actual delivery dates.

Backlog and lifecycle reports are as-of-date views: later-created orders,
credit changes and cancellations are excluded. Order-intake totals use
acceptance-date month. Cancellation amounts use original order unit prices.
Transaction-currency totals remain separate from frozen GBP equivalents.
Ageing is measured from the acceptance/order-creation date.

## Capacity exposure

The diagnostic resolves the exact active manufacturing revision used by the
company run and reuses standard-cost routing and cumulative-yield conventions.
It reports internal machine-hours by work centre, direct labour-hours by
facility, and outsourced processing units/cost, grouped by requested delivery
month. Resale products and services are classified separately. These are gross
indicative resource requirements before inventory availability, credit
clearance, capacity allocation or scheduling; no production is scheduled.

Strategy comparison uses the quotation engine's stable request-keyed decision
and response-time random streams, with at least 30 common seeds. Outcomes are
synthetic, not empirically calibrated. Estimated standard-cost surplus is
reported only where a cost is available and is not accounting profit.

## CLI

```powershell
enterprisesim generate-orders --quotation-run quote-reference --run orders-reference --created-through 2026-04-30
enterprisesim order-summary --run orders-reference --as-of 2026-04-30
enterprisesim order-intake-report --run orders-reference --as-of 2026-04-30
enterprisesim backlog-report --run orders-reference --as-of 2026-04-30
enterprisesim backlog-capacity --run orders-reference --as-of 2026-04-30
enterprisesim cancel-order --run orders-reference --order SO-Q-EXAMPLE --sku SKU-001 --date 2026-04-30 --quantity 1 --reason customer_request
enterprisesim export-sales-orders --run orders-reference --as-of 2026-04-30 --output sales-orders.csv
enterprisesim export-order-lines --run orders-reference --as-of 2026-04-30 --output sales-order-lines.csv
enterprisesim export-order-events --run orders-reference --as-of 2026-04-30 --output sales-order-events.csv
enterprisesim compare-order-strategies --reference-run quote-reference --higher-run quote-plus15 --count 30
```

Order header CSVs include run and lineage IDs, customer, date, currency, frozen
order values and distinct lifecycle statuses. Line CSVs add product/division,
facility, unit, ordered/cancelled/fulfilled/outstanding quantities, transaction
and frozen GBP prices, indicative cost and delivery dates. Event CSVs contain
dated credit-status and cancellation events visible at the selected as-of date.
