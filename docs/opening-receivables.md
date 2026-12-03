# Opening receivable support

`seed-opening-receivables` creates one fictional GBP-only legacy balance per
seeded customer. The GBP 12m existing opening journal debit is allocated by
customer reference demand weights using largest-remainder pence rounding.
Invoice dates are synthetic dates in the last quarter of 2020; due dates use
the seeded customer terms. The weights do not prove the actual composition of
historical receivables. These details support, and do not repost, the opening
journal. They are not new sales invoices.

`reconcile-opening-receivables` compares carrying values to account 1100 in
the existing opening journal and exits nonzero on a difference. Repeated seeding
checks the expected records and rejects conflicting changes without overwriting
them. Current and overdue dates are represented, but settlements, payment
allocation, FX, expected credit losses and operational customer credit decisions
are not implemented. Future allocation or changes to these records must be
designed as explicit, auditable transactions rather than silently reseeding.
