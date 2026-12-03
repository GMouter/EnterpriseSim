# Credit control and customer risk

## Scope and separation

Credit decisions are persisted in named `CreditRun` projections. They do not
change the source sales orders, quotation or pricing records, demand requests,
receivables subledger, or general ledger. A credit run is bound to one sales
order run, one dated exposure snapshot, and one versioned policy fingerprint.
Alternative policies therefore assess the same order population independently.

An approved decision is eligible for a future production-release process;
approval does not release an order in the existing sales-order lifecycle.
Held and rejected orders remain commercially open and outstanding. Rejection
does not cancel an order. The existing sales-order `credit_status` field is
left unchanged; credit status is read from the run-specific decision history.
No inventory, manufacturing capacity, invoices, payments, or accounting
journals are created.

## Exposure snapshots and temporal boundary

The opening receivables subledger and control balance are dated 1 January 2021.
They are not carried forward to the 2026 order population and are never read by
the snapshot generator. Current development has no continuous accounting or
payment simulation between those dates.

`generate-credit-snapshot` instead creates an explicitly labelled
`synthetic_demonstration` snapshot. Its default GBP 12,000,000 is a configurable
reference exposure amount, not a verified receivables balance. The total is
allocated deterministically to customer profiles, by credit limit for healthy
and normal profiles and by demand weight for distressed profiles. Largest
remainder allocation preserves the total to the penny. Existing healthy,
normal, and distressed age-band fractions are taken from
`receivables_health.json`. Synthetic oldest-overdue ages (45, 75, and 120 days
respectively) are additional assumptions in `credit_policies.json`.

The snapshot records current, 1–30-day overdue, and 31+-day overdue GBP values,
maximum overdue age, customer risk classification, and payment terms. It has a
date, source label, configuration version, and fingerprint. Assessment rejects
snapshots later than order activity, later than the assessment date, or older
than the configured 365-day window. It does not silently fall back to opening
receivables. The schema allows a future `simulated_receivables` source, but this
phase deliberately implements only synthetic snapshots.

The configured age fractions are healthy 90% / 8% / 2%, normal 75% / 20% / 5%,
and distressed 35% / 35% / 30% (current / overdue 1–30 / overdue 31+).

## Policy and decision methodology

All three policy profiles are illustrative, uncalibrated assumptions. Their
exact values are in `src/enterprisesim/data/credit_policies.json`.

| Policy | Global limit multiplier | Risk limit multipliers (low / medium / high) | Utilisation caps (low / medium / high) | Max overdue fraction (low / medium / high) | Max overdue age, days (low / medium / high) | High-risk action | Manual review thresholds GBP (low / medium / high) |
|---|---:|---|---|---|---|---|---|
| Conservative | 0.85 | 1.00 / 0.85 / 0.65 | 80% / 75% / 60% | 10% / 8% / 5% | 30 / 30 / 15 | Reject high risk | 50,000 / 40,000 / 25,000 |
| Balanced | 1.00 | 1.10 / 1.00 / 0.80 | 95% / 90% / 75% | 30% / 25% / 15% | 90 / 75 / 45 | Hold high risk | 150,000 / 125,000 / 75,000 |
| Growth | 1.20 | 1.25 / 1.15 / 1.00 | 100% / 98% / 90% | 50% / 45% / 35% | 180 / 150 / 120 | Hold high risk | 300,000 / 250,000 / 150,000 |

Each risk rule also defines its credit-limit multiplier, maximum overdue
receivable fraction, maximum overdue invoice age, and high-risk action.
Customer-specific limit, risk, and restriction overrides are effective-dated
in policy configuration. They are applied only for their effective dates.
Authorised manual decisions are separate dated records and require both an
authorizer and a reason.

The effective policy credit limit is the existing customer-profile GBP limit
multiplied by the global and risk-class multipliers, unless a dated customer
override supplies an absolute GBP limit. Manual review applies when an order's
proposed GBP exposure is strictly greater than its risk-class threshold.

Orders are processed by creation date, then stable order reference, then order
ID. The decision exposure is:

```
outstanding receivables
+ active reservations for other approved orders in this credit run
+ proposed GBP value of this order
```

Pending orders do not count as reservations. The current order's own prior
reservation is excluded when reassessing it. Decisions apply restrictions and
overdue rules, then manual-review thresholds and the maximum utilisation cap.
An authorised manual override takes precedence for its effective date.
Approval and reservation adjustment are committed atomically. Held and
rejected orders create no active reservation. A cancellation creates a dated,
idempotent reservation-release event in every derived credit run with an
active reservation.

Transaction-currency commitments are retained on reservations. For policy
exposure, orders are valued in GBP using the frozen GBP amount captured when
the accepted quotation became an order; no later FX rate or revaluation is
used. Synthetic receivables are already denominated in GBP. This avoids
future-rate leakage and keeps policy comparisons like-for-like.

## Reporting and exports

`credit-summary` reconciles approved, held, rejected, and pending counts and
outstanding frozen GBP values to all eligible outstanding orders visible at
the requested as-of date. It reports customer exposure, utilisation, limits,
over-limit customers, overdue ageing, active reservations, reason-code counts,
top-five approved-backlog concentration, and indicative standard-cost surplus
coverage. Accepted/approved order values are backlog commitments, not
recognised revenue. Cost surplus is indicative and only uses supported
standard-cost lines.

The following CSVs are available:

- `export-credit-decisions`: one latest-as-of decision per order, with policy,
  order/customer IDs, exposure components, decision, and reason codes.
- `export-customer-exposures`: one row per customer in the snapshot, including
  ageing, credit limit, utilisation, and run-scoped backlog.
- `export-credit-reservations`: active reservation balance by order, retaining
  transaction currency and amount alongside frozen GBP.
- `export-credit-events`: dated reserve/release event history, including
  idempotency key and reason.
- `export-credit-overrides`: dated authorised override history, including the
  authorizer and recorded reason.

Every report filters future decisions, orders, and reservation events out of
historical as-of output.

## Reproduction

After database initialisation and the existing Phase 3B.4 order run is present:

```powershell
enterprisesim validate-credit-config
enterprisesim generate-credit-snapshot --name credit-normal-2025-12-31 --date 2025-12-31 --profile normal
enterprisesim compare-credit-policies --order-run reference-orders --snapshot credit-normal-2025-12-31 --as-of 2026-04-30
enterprisesim credit-summary --run credit-compare-balanced --as-of 2026-04-30
```

Create comparable health-profile snapshots and run the same policy with:

```powershell
enterprisesim generate-credit-snapshot --name credit-healthy-2025-12-31 --date 2025-12-31 --profile healthy
enterprisesim generate-credit-snapshot --name credit-distressed-2025-12-31 --date 2025-12-31 --profile distressed
enterprisesim compare-credit-profiles --order-run reference-orders --snapshots credit-healthy-2025-12-31 credit-normal-2025-12-31 credit-distressed-2025-12-31 --policy balanced --as-of 2026-04-30
```

Run names, order-run names, and dates should be adapted to the local database.

## Limitations

There is no empirical customer-default calibration, payment simulation,
settlement history, bad-debt model, IFRS 9 impairment, or verified 2026
receivables dataset. Exposure assumptions are synthetic and are not forecasts.
Reservations are run-scoped commitments and do not transfer to actual
receivables because invoicing is outside this phase. The system does not
automatically choose or activate a policy. A future simulated-receivables
adapter must transfer exposure to receivables atomically to avoid
double-counting.
