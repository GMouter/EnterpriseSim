# Development backlog and known limitations

This document records known limitations and deferred work at the Phase 3B.4
development baseline. It is a planning aid, not a commitment to implement every
item in the listed order.

## Current boundary

The application currently models synthetic economic conditions, customer
demand, indicative pricing, quotation conversion, accepted-quotation sales
orders and order backlog. It does not yet model production execution,
fulfilment, dispatch, invoices, revenue recognition, operational accounting
or financial statements driven by simulated commercial activity.

Economic, demand, pricing, quotation and customer-conversion assumptions are
synthetic. They are deterministic/configurable where implemented, but are not
empirically calibrated. Purchase requests, proposed prices, accepted
quotations, orders and backlog must not be interpreted as realised sales or
accounting results.

## Deferred functional work

- **Credit workflow:** implement explicit approval decisions, exposure
  controls and appropriate dated lifecycle reporting. Orders currently start
  pending approval; the application does not make credit decisions.
- **Production and inventory execution:** introduce inventory availability,
  production scheduling, work execution, yield/scrap, stock movements and
  goods dispatch only after the required operational rules and validations are
  defined.
- **Order fulfilment:** record partial and complete fulfilment, actual
  delivery dates, cancellations and amendments with auditable event histories.
  The current order foundation deliberately generates no fulfilment events.
- **Accounting integration:** define and validate the accounting treatment
  before introducing operational journals, invoicing, revenue recognition,
  receivables, cash receipts or accounting FX movements. Preserve the existing
  opening balances and opening receivables reconciliation.
- **Commercial response realism:** review the synthetic conversion and
  response-time assumptions when calibration evidence is available. Do not
  describe the current model as observed customer behaviour.

## Deferred technical work

- **PostgreSQL verification:** the schema is designed for PostgreSQL, but the
  project has not been integration-tested against a live PostgreSQL instance.
- **Database growth and report performance:** exercise demand, quotation and
  order reporting at larger volumes; add indexes or query restructuring only
  where measured workloads justify them.
- **Lifecycle concurrency:** validate duplicate order generation and event
  updates under concurrent workers and database isolation modes before
  supporting parallel processing.
- **Contract and export stability:** formalize versioned public schemas for
  CLI JSON and CSV outputs before treating them as long-lived integration
  contracts.
- **Validation automation:** retain the full pytest suite and Alembic
  autogeneration check as baseline gates; add automated type checking, linting,
  migration upgrade/downgrade coverage and supported-database integration
  tests when their tooling and CI environment are established.
- **Repository hosting and collaboration:** this baseline is local only. No
  remote repository, CI pipeline, release process or contribution workflow has
  been configured.

## Baseline verification

At baseline establishment, the reported full test suite is 114 passing tests.
The SQLite database is at Alembic head `7a18c6c8df3c`, and the opening balance
sheet and opening receivables reconcile. These results should be re-run when
the code or schema changes; they are not guarantees about another database or
runtime environment.
