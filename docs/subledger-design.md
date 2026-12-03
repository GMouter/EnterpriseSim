# Opening subledger design (future)

The existing opening journal remains the only source of opening ledger balances.
Phase 3A did not create opening subledger records. Phase 3B now provides
[synthetic GBP-only receivables](opening-receivables.md). Reconciliation must
compare detailed carrying amounts to the ledger **at the same date and
currency**, produce differences with supporting record identifiers, and block
posting or closing until material differences are resolved.

| Ledger account | Opening GBP | Future detail |
|---|---:|---|
| 1100 receivables | 12m | Customer open invoices and credits, original/document currencies, transaction and due dates, rate, outstanding GBP carrying value. |
| 2000 payables | 8m | Supplier open invoices and credits with the same controls. |
| 1200 raw materials | 4m | Material/location lots, quantity, unit, cost layers and GBP carrying value. |
| 1210 work in progress | 3m | Production orders, completed operations, materials, labour and allocated overhead. |
| 1220 finished goods | 5m | Product/location quantities and cost layers. |
| 1500 property, plant and equipment | 21m | Asset register, cost, accumulated depreciation, impairment and net book value. |
| 2300 short-term debt | 3m | Loan facilities, maturities, currency and amortised carrying values. |
| 2500 long-term debt | 15m | Loan facilities and maturity classifications. |

A future migration should create these independent detail tables with stable
identifiers, dates, currency references and foreign keys; introduce a snapshot
as-of date and source provenance. Import an externally justified opening
breakdown in one transaction, validate that each detailed total equals the
existing journal balance, and mark the snapshot reconciled. The import must
not post a second opening journal. Missing detail must remain explicitly
unreconciled, not invented or plugged automatically. Subsequent operational
events would update subledgers and post uniquely referenced journals atomically.
No model here claims IFRS-complete recognition, valuation or disclosure.
