# Architecture and future interfaces

The `src/enterprisesim` package separates configuration (`config`), ORM schema
(`models`), exact money (`money`), connection/migrations (`db`), chart
(`chart`), posting (`posting`), seed (`seed`), reporting (`reports`) and CLI
(`cli`). The initial Alembic revision is packaged with the application; the
CLI uses a live SQLAlchemy connection, including SQLite foreign-key settings.
`alembic.ini` also supports normal Alembic commands from the source directory.

## Posting boundary

`post_journal(session, company_id=..., period_id=..., reference=...,
posting_date=..., description=..., lines=[PostingLine(...)])` owns one
transaction and requires a session without an active transaction. For a larger
unit of work, `post_journal_in_transaction` requires an existing transaction;
its caller must roll back if it raises. It validates the complete entry before
insertion and flushes before returning. The database uniquely constrains the
company/reference pair even under concurrent attempts; a race can raise an
SQLAlchemy `IntegrityError`. Failures propagate and the owning context rolls
back. Returned ORM objects normally expire on commit; use a session with
`expire_on_commit=False` or access while attached if needed.

All amounts are reporting-currency `Decimal` values with at most two decimal
places, stored as signed 64-bit integer minor units, including on SQLite. This
avoids SQLite's floating-point numeric affinity and round-trip errors. Non-finite
and over-precision values and values outside the supported magnitude are
rejected. SQL queries over monetary columns see **pence**, not pounds. Exchange
rates are non-monetary `NUMERIC(20,10)` and are quoted as units of quote currency
per one unit of base currency.

The service is the mandatory ledger write boundary: the database enforces
foreign keys, unique references and one positive side per line, but cannot
enforce journal-wide balancing, period/company matching, open periods or account
postability against arbitrary direct SQL. Restrict direct database write access
in any production deployment. There is no journal-edit, reversal, or user
authorisation API yet.

## Extension points

- Sales and procurement can provide source documents and explicit references,
  dates, period IDs, and balanced reporting-currency posting lines.
- The inventory package separates dated stock quantities, weighted-average
  carrying value, warehouse locations and reservations from the general ledger.
  Its opening subledger reconciles to existing controls without reposting the
  opening journal; its movement service is run-scoped and currently writes no
  accounting entries.
- FX processing can supply sourced exchange rates and translated journal amounts;
  no automatic conversion exists here.
- Future simulation and forecasting can read validated configuration, explicitly
  initialise their own seeded NumPy generators, and generate auditable journals
  through the posting boundary. Forecast periods are calendar-year containers
  only, not forecasts.
- Reporting consumers can use `trial_balance` and `opening_balance_sheet`,
  both derived from ledger lines. They do not replace full financial statements.

The economic environment is a separate, run-scoped module; see
[economics](economics.md). It neither calls the journal service nor writes
accounting exchange rates. There are no external API calls, synthetic accounting transactions,
valuation models, frontends, or Power BI automation. Commercial simulation
outputs remain explicitly separate from the accounting ledger.

The inventory foundation provides a synthetic 2021 snapshot and controlled
movement APIs, not continuous stock continuity into 2026. See
[inventory](inventory.md) for allocation provenance, WIP limitations,
weighted-average rules, as-of semantics and reproduction commands.

Procurement composes with the inventory service at a caller-owned transaction
boundary: a goods receipt and its inventory movement either both persist or
both roll back. Procurement runs are bound to an economic run and a separate,
empty operational inventory run; supplier profiles, requisitions, selections,
purchase orders, cancellation events, receipts, and inventory postings remain
run-scoped/auditable. Receipt carrying values are not journaled. See
[procurement](procurement.md) for pricing, FX, ownership, synthetic outcomes,
and lifecycle limitations.

The MRP package consumes dated order, credit, manufacturing, inventory, and
optional procurement snapshots without changing their source records. It
fingerprints inputs and creates immutable demand/material/operation plans.
Positive material proposals can be released atomically as requisitions through
the procurement service, but do not reserve inventory or execute production.
See [MRP](mrp.md) for as-of rules, netting, assumptions, and the matched
demonstration workflow.

Finite-capacity scheduling is a separate immutable projection over one MRP
snapshot. It applies deterministic dispatch rules and persisted hourly machine
and facility-labour calendars, validates operation precedence and capacity, and
does not release production or reserve inventory. See
[production scheduling](scheduling.md) for its synthetic calendar,
material-readiness semantics, CLI, and limitations.

The execution package creates immutable production-order input snapshots from
scheduled batches and authorizes dated release only after commercial/credit
checks and physical stock allocation. It uses caller-transaction inventory
reservation helpers so a material reservation set and release event persist
together or roll back together. Cancellation releases active reservations but
does not undo event history. Separate compatible inventory runs isolate
alternative execution policies. No production operation, material issue,
inventory value change, WIP, finished goods, revenue, or accounting journal is
created. See [production order release](production-execution.md).
