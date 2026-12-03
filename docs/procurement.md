# Supplier purchasing and procurement

Phase 3C.2 adds versioned supplier-material purchasing profiles, dated price
snapshots, run-scoped requisitions and supplier selections, purchase orders,
dated cancellation/delivery events, quality outcomes, and atomic goods receipts
into isolated inventory runs. This is a purchasing and physical-receipt
simulation foundation; it does not create supplier invoices, accounts payable,
cash movements, or general-ledger journals.

## Assumptions and temporal boundary

The built-in `procurement-synthetic-v1` configuration supplies deterministic
supplier-price ranges, capacity and lead-time assumptions, delivery reliability,
quality acceptance, freight, and three illustrative supplier-selection
weightings. The cost-focused, balanced, and resilience-focused policies are
alternatives only; none is automatically selected as the company's policy.
Supplier-material prices and performance are synthetic, not quotations or
observed supplier data.

Purchase prices use effective supplier profile inputs, released economic
observations available on the decision date, and transaction-date FX. Economic
commodity, energy, freight, and FX changes are applied once. FX follows the
project convention of foreign currency units per GBP, so a foreign-currency
purchase value is divided by that rate to derive GBP. Missing or unreleased
required inputs fail explicitly rather than being carried forward from an
unavailable date. Price snapshots retain the contributing observation IDs and
calculation inputs.

Procurement runs link one company, one covered economic run, and one empty
non-opening inventory run. The synthetic 2021 opening inventory is not assumed
to remain available for the 2026 demonstration. The Q1 2026 demonstration uses
the same 12 synthetic requirements and economic path across three independent
inventory/procurement branches. Delivery outcome streams are seeded separately
by supplier, line, receipt sequence, and outcome dimension, so another policy
branch cannot consume or change a branch's random stream.

The service models quantities in the inventory item's unit and preserves
transaction currency, order-date GBP equivalent, receipt-date GBP valuation,
and freight separately. Accepted and quarantined physical receipts enter
inventory carrying value; supplier-rejected quantity does not. Quarantined
quantity is held in quality locations. Receipt postings and inventory movement
creation are atomic. Partial receipt freight is allocated cumulatively to avoid
duplication. VAT, duties, title-transfer contract terms, invoice matching,
supplier payment terms in cash flow, and operational purchasing authority are
not modeled; the simulation treats physical receipt as the recognition point
for accepted and pending-inspection goods, explicitly as a synthetic
demonstration convention.

## CLI workflow

Commands run after database initialization, company/master-data seed,
manufacturing activation, inventory-master setup, and creation of a suitable
economic run. Use unique run names and inventory-run keys for each branch.

```powershell
enterprisesim validate-procurement-config
enterprisesim seed-supplier-profiles
enterprisesim supplier-profile-report
enterprisesim run-procurement-demo --economic-run procurement-economics --run-prefix procurement-q1
enterprisesim compare-procurement-strategies --runs procurement-q1-cost-focused procurement-q1-balanced procurement-q1-resilience-focused --as-of 2026-03-31
enterprisesim procurement-report --run procurement-q1-balanced --as-of 2026-03-31
enterprisesim supplier-performance-report --run procurement-q1-balanced --as-of 2026-03-31
enterprisesim export-procurement --run procurement-q1-balanced --as-of 2026-03-31 --output procurement-q1.csv
```

For manual runs, create an empty inventory branch and procurement run, then
create requisitions, select suppliers, generate orders, simulate delivery, and
process receipts:

```powershell
enterprisesim create-inventory-run --run procurement-stock --start 2026-01-01 --end 2026-03-31
enterprisesim create-procurement-run --run procurement-manual --inventory-run procurement-stock --economic-run procurement-economics --strategy balanced --start 2026-01-01 --end 2026-03-31
enterprisesim create-procurement-requisition --run procurement-manual --reference req-001 --request-date 2026-01-01 --required-date 2026-02-20 --facility-id 1 --item-code MAT:MAT-001 --quantity 100 --priority normal --reason "Planned material requirement"
enterprisesim select-procurement-suppliers --run procurement-manual
enterprisesim generate-purchase-orders --run procurement-manual
enterprisesim simulate-procurement-deliveries --run procurement-manual --through 2026-03-31
enterprisesim process-procurement-receipts --run procurement-manual --through 2026-03-31
```

Replace `--facility-id 1` with a facility ID belonging to the configured
company. The demonstration helper creates the three isolated inventory
branches and matched requisitions for convenience. Use
`cancel-purchase-order-line` for a dated, reason-coded partial or full
cancellation before delivery simulation has advanced beyond the event date.
The demonstration helper creates the three isolated inventory branches and
matched requisitions for convenience. Use `cancel-purchase-order-line` for a
dated, reason-coded partial or full cancellation before delivery simulation
has advanced beyond the event date.

Procurement reports are as-of views: decisions, cancellations, deliveries,
receipts, and inventory postings later than the requested date are excluded.
Purchase commitments are not spend recognized by accounting, inventory value
is not cash paid, and received materials are not proof of production
consumption.

## Future interfaces and limitations

The stable run, requisition, PO-line, supplier-profile, receipt, and inventory
movement identifiers are intended for later integration with planning and BI.
The purchasing-profile boundary can later receive contracted prices and
verified supplier scorecards. PO and receipt identifiers provide source links
for a future invoice-matching and accounts-payable interface. No supplier
invoices, operational replenishment, MRP, production consumption, or
procurement accounting are implemented here. PostgreSQL behavior remains
untested against a live server.
