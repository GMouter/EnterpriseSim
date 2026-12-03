# Manufacturing feasibility audit

Run `enterprisesim manufacturing-feasibility` after seeding the manufacturing
masters. This is a reference calculation, not a sales or production forecast.
Annual revenue is split equally across active products within each division,
because the existing configuration specifies no product-level revenue mix.
Volume equals allocated annual GBP revenue divided by the product reference
price and is fractional rather than an order count. Resale and service
offerings have no production load.

For each manufactured product, work-centre load is annual volume times
`(unit machine hours + setup hours / batch size) / cumulative downstream
yield`. Direct labour uses the same formula with labour hours. Material
requirements use `volume * BOM quantity / (1 - scrap rate) / total routing
yield`, assuming consumption before the first operation. This corrects the
earlier audit's independent-yield treatment. Existing master-data standard
costs retain the legacy non-cascaded convention and are labelled accordingly;
they are not silently changed. Physical inventory, constraints
and operating schedules are not modelled.

Theoretical machine capacity is machine count times shifts times hours times
days. Maintenance reduces this to existing Phase 3A capacity; an additional
practical utilisation assumption, default 85%, is applied to that result.
Site-level available direct labour is headcount times weekly hours times
46 weeks, multiplied by the same utilisation factor. The practical factor and
working weeks are explicit CLI parameters, **not** company specifications.
Production labour is shared across work centres rather than counted as
independently available to each. Real shifts, skills, holidays, absence and
cross-training would require more detail.

Reported workforce costs are headcount times salary times (1 + employer
fraction). The GBP 25/hour machine rate and GBP 20/hour labour rate in the
existing standard cost calculation are separate by assumption. Their
composition has not been validated against actual cost records; in particular
it is unknown whether machine rates contain other overheads. Standard costs
already contain a labour charge, so workforce costs **must not** be added to
standard costs as if independent. Indirect and administrative workforce costs
are only a partial overhead estimate; rent, depreciation, utilities, sales
costs, finance costs and taxes are not modelled. Consequently this audit cannot
establish EBITDA or full company profitability.

The 80m target cannot be achieved under this allocation with existing practical
machine capacity: all six centres are overloaded. This is not a claim that no
possible product mix or other business arrangement could achieve the target.
Do not silently adjust prices, work centres, productivity or headcount to force
a target. This finding requires an explicit future planning decision.
