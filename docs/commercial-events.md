# Commercial events and customer dynamics

## Run-scoped design

Commercial events are optional, immutable inputs to a newly created
`CompanySimulationRun`. `commercial_event_runs` records the generation mode,
configuration version and fingerprint, seed, and input fingerprint.
`commercial_events` stores each event's key, type, target, effective interval,
magnitude, parameters, reason code, source, and per-event fingerprint.
`customer_state_projections` stores the resulting effective-dated state without
overwriting `Customer` or `CustomerProfile`. Contract demand is separately
stored in `commercial_contract_demand` and gets request references distinct
from ordinary demand. The unique event-run relation prevents adding a second,
conflicting scenario to a completed demand run.

The supported event types are customer acquisition/loss/expansion/contraction,
major contract award/cancellation, credit deterioration, insolvency,
competitive pressure, and relationship improvement. Inputs are validated by
Pydantic against `src/enterprisesim/data/commercial_events.json`; the config
version and full canonical JSON are fingerprinted. Effective dates must lie
inside the demand horizon. Events and state transitions are processed by
effective date and stable event key. Same-date state transitions therefore
have deterministic ordering.

The event generator has independent, SHA-256-namespaced NumPy random streams
for event counts and event details. Its stream keys include the explicit event
seed, demand run name, and purpose; it does not draw from demand, quotation, or
economic random streams. Reusing the same inputs reproduces the same events.
Stochastic sampling selects at most one primary event per existing customer
per run. A sampled contract cancellation creates an earlier synthetic award
prerequisite so the cancellation refers to a real contract in that same run.
This prerequisite can make the generated event count exceed the sampled
primary-event count, but never the configured maximum.

## State and engine behavior

State queries take an as-of date and use only projections effective by that
date. Temporary expansions, contractions, competitive pressure, relationship
improvements, and contract awards reverse or expire after their inclusive end
date; customer loss, acquisition, credit deterioration, and insolvency are
persistent. Inactive customers generate no new ordinary purchase requests.
Expected demand is weighted by each active day's demand multiplier. Contract
orders are modeled as separate incremental demand and are not merged into
ordinary requests.

The quotation engine freezes the relationship and competition-adjusted
acceptance probability at quotation creation, along with the relevant state
values. Historical quote terms and outcomes are not rewritten. Credit
assessment uses the dated customer risk and restriction state. Insolvency
blocks new approvals, while already approved orders remain identifiable as
commitments requiring review. No event automatically cancels an order; an
authorised cancellation must use the existing order cancellation service,
which releases the appropriate run-scoped credit reservation. Event impact
reporting identifies outstanding commitments that existed when an applicable
loss, contraction, contract cancellation, credit deterioration, insolvency,
or competitive-pressure event took effect.

Events affect only their demand run and derived pricing, quotation, order, and
credit runs. A baseline and event scenario must use matched economic inputs,
demand config and seed; quotation runs must use the same conversion seed and
policy; credit runs must use the same policy. Comparison reports count common
request references and scenario-only requests, and exclude future events,
orders and decisions at the requested as-of date. Commercial commitments and
approved backlog are not revenue.

## Synthetic assumptions and limitations

The bundled configuration is illustrative, not calibrated evidence. It sets
the mean event frequency to 0.015 per customer-month and caps a run at 50
events. Event-type weights are: acquisition 8%, loss 8%, expansion 16%,
contraction 12%, contract award 8%, contract cancellation 4%, credit
deterioration 12%, insolvency 3%, competitive pressure 17%, and relationship
improvement 12%. Severity ranges are 5-25% for acquisition, 10-40% for
expansion and contraction, 5-30% for competitive pressure and relationship
improvement, and fixed 100% for loss and insolvency. Contract quantities are
10-100 units per month. Configured temporary-event durations are 30-180 days.
The exact validated values, including all event-specific ranges, are in the
bundled JSON rather than duplicated in code.

There is no validated synthetic-customer identity or attribute catalogue.
Therefore an acquisition event activates a selected existing fictional
customer profile that is treated as an inactive prospect only in that run;
the shared customer master is unchanged. The event frequency, probabilities,
magnitudes, contract quantities, and event impact results are not forecasts.
Insolvency does not model debt recovery, bad debt, IFRS 9, payment behavior, or
write-offs. The system does not create invoices, revenue, accounting journals,
production, inventory, dispatch, or manufacturing-capacity reservations.

## Q1 2026 matched demonstration

The checked-in example was run against the same `phase3b6-demo-economics`
economic path with demand seed 42, quotation conversion seed 42, one shared
normal-profile synthetic exposure snapshot dated 31 December 2025, and the
balanced credit policy. The explicit scenario contains six events: customer
001 expansion, customer 002 loss, a customer 003 pump contract award,
customer 004 insolvency, customer 005 competitive pressure, and customer 006
acquisition. This is one synthetic matched run, not a statistical estimate.

| Metric (as of 31 March 2026) | Baseline | Event scenario | Event minus baseline |
|---|---:|---:|---:|
| Expected demand (units; mixed products) | 17,336.75 | 17,240.47 | -96.29 |
| Expected reference value | GBP 20,109,107.99 | GBP 20,005,443.82 | GBP -103,664.17 |
| Purchase requests | 2,256 | 2,238 | -18 |
| Accepted quotations | 1,031 | 1,021 | -10 |
| Accepted quotation value | GBP 9,176,690.10 | GBP 9,114,341.59 | GBP -62,348.51 |
| Gross order intake | GBP 9,176,690.10 | GBP 9,114,341.59 | GBP -62,348.51 |
| Credit-approved backlog | GBP 4,475,517.72 | GBP 4,485,968.15 | GBP 10,450.43 |
| Credit-held backlog | GBP 4,189,400.81 | GBP 4,084,803.86 | GBP -104,596.95 |
| Credit-rejected backlog | GBP 511,771.57 | GBP 543,569.58 | GBP 31,798.01 |
| Active credit reservations | GBP 4,475,517.72 | GBP 4,485,968.15 | GBP 10,450.43 |
| Top-five share of approved backlog | 20.14% | 20.09% | -0.05 pp |
| Synthetic overdue exposure | GBP 3,000,000.00 | GBP 3,000,000.00 | GBP 0.00 |
| Customers above credit limits | 0 | 0 | 0 |
| Outstanding commitments identified for event review | 0 / GBP 0.00 | 3 / GBP 15,907.22 | 3 / GBP 15,907.22 |
| Indicative approved-order standard-cost surplus | GBP 1,682,879.29 | GBP 1,684,707.04 | GBP 1,827.75 |

The matched demand populations shared 2,232 request references; the baseline
had 24 additional references and the event run had 6. The credit decision
categories reconcile to order values in both runs. The five
`commercial_insolvency_restriction` reasons in the event scenario block new
credit approvals. The overdue figure is the same synthetic snapshot in both
cases, not a verified 2026 balance. The commitment-review list identifies
existing open orders but does not cancel them. The indicative standard-cost
surplus applies only to orders with supported cost estimates. None of these
amounts are recognised revenue.

## Commands

The event-specific commands are:

```powershell
enterprisesim validate-commercial-events
enterprisesim inject-commercial-events --economic-run phase3b6-economics --run phase3b6-event --start 2026-01-01 --end 2026-03-31 --seed 42 --events examples\commercial-events-q1-2026.json
enterprisesim generate-commercial-events --economic-run phase3b6-economics --run phase3b6-stochastic --start 2026-01-01 --end 2026-03-31 --seed 42 --event-seed 2026
enterprisesim customer-state-report --run phase3b6-event --as-of 2026-02-28
enterprisesim commercial-events --run phase3b6-event --as-of 2026-03-31
enterprisesim export-commercial-events --run phase3b6-event --as-of 2026-03-31 --output commercial-events.csv
```

End-to-end matched scenario reproduction, including demand, pricing,
quotations, orders, credit, and impact comparison, is described in the
repository README. Run names must be unique in the target database.
