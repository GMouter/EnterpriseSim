# Accounting assumptions and limitations

The opening journal dated 1 January 2021 debits cash 5m, receivables 12m,
raw materials 4m, work in progress 3m, finished goods 5m, other current assets
1m, property/plant/equipment 21m and intangibles 1m. It credits trade payables
8m, accruals 3m, tax payable 1m, short-term debt 3m, long-term debt 15m,
other liabilities 2m, share capital 5m and retained earnings 15m. These figures
are GBP and total 52m on each side.

The accounting framework is **simplified UK-adopted IFRS principles**, not a
claim of IFRS compliance. In particular:

- The opening figures are taken as given net carrying amounts. There is no
  evidence of historical cost, accumulated depreciation, impairment, useful
  lives or detailed asset registers.
- There is no operational revenue recognition, inventory accounting, tax,
  deferred tax, lease, pension, consolidation, impairment, foreign-currency
  revaluation, cash-flow statement, disclosure or period-close calculation.
  The separate inventory foundation provides synthetic opening detail and
  non-posting weighted-average movement services; it is not an IFRS inventory
  valuation or operational journal integration.
- GBP is the specified reporting currency; EUR and USD are supported as
  master-data currency codes only. No exchange rates or transaction currency
  amounts are invented and there is no conversion or gain/loss posting.
- Periods are assumed to coincide with calendar years; all are initially open.
  The 2026-2030 periods carry no forecast values. The specified targets are
  assumptions, not realised performance.
- The accounts are general-ledger categories, not a fully mapped statutory
  chart or automated IFRS statement presentation. Trial balances are net by
  account; the opening balance sheet is not a complete set of financial
  statements. The data model does not lock posted journals against direct SQL
  edits and does not provide audit timestamps, user access control, or
  reversal workflows.

These are intentional Phase 1 boundaries and should be addressed before using
the system for statutory or operational accounting.
