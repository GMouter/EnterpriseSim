# Manufacturing planning masters

This document describes the **original reference masters**, not the selected
design. See [active manufacturing](active-manufacturing.md) for the hybrid
configuration and its separate costing interface.

These are fictional planning assumptions, not operating history. They do not
create inventory, orders, payroll, sales or accounting entries. Run the existing
company seed first, then `seed-manufacturing`. Repeating it checks seeded fields
and raises on conflicting changes rather than overwriting them. All seeding is
within one database transaction. A different configuration or seed will normally
conflict with existing data; there is no automatic update or destructive reset.

## Sites and workforce

Factory A is Sunderland, 210 employees; B is County Durham, 140. The original
Phase 1 facility records and locations remain untouched so that the original
seed remains idempotent. `factory_profiles` supplies the more specific synthetic
locations. Existing five departments are reused; six additional departments
and a cost centre per factory/department are added. Headcounts are planning
groups, not employees. Each group has salary, employer cost, weekly hours,
skill, shifts and direct/indirect/administrative classification.

The fixed headcount allocation per site is in `manufacturing.seed.DEPARTMENTS`.
Wages are synthetic GBP/year and employer cost is a proportion of salary.
Direct production groups use two shifts; other groups are day-shift. Two shifts
at four operators for each of the three work centres require 24 daily positions
per factory, below each site's direct production headcount (105 and 65). This
is a broad check, not an actual staffing schedule.

## Products, materials, bills and routes

The catalogue contains 6 pumps, 5 hydraulics, 6 precision components, 4
controls and 4 spares/services. Of these 22 are manufactured, one is
resale and two services; service products have no BOM or route. Factory A
manufactures the replacement bearing kit. Division targets
remain in the existing division records and total GBP 80m. Division planning
margin assumptions are 30%, 32%, 28%, 35% and 42% respectively; these are not
realised margins.

Sixty synthetic materials cover steel, aluminium, castings, bearings, seals,
fasteners, hydraulic components, motors, electronics, sensors, boards and
packaging. Each category has five generic variants and a GBP reference price,
unit, lead time, minimum, safety stock, storage and economic-index code. They
are placeholders for planning, not engineered specifications or historical
quotes. Category-based BOMs use five components per product (four in the
spares division) at two units each, 5% scrap and version 1 effective
2021-01-01. Units must match their material. A BOM references materials only,
not other products or BOMs; circular subassemblies are structurally impossible.
There is no multi-level BOM or effective-date selection in cost reporting, which
currently rejects multiple versions.

Each manufactured product has machining, assembly and testing operations in
its factory. Every operation has one hour setup per batch of ten and two hours
each of machine and labour time per unit, at 98% expected yield. The three
work centres at each site each have four machines, two 7.5-hour shifts for
240 days, less 10% planned maintenance: **12,960 machine-hours/year** per
centre. This is machine capacity, not the sum of independent production
capacities or a production schedule.

Indicative material cost is `sum(quantity * GBP unit price / (1 - scrap))`.
Machine and labour cost are `sum((unit hours + setup hours/batch size) *
hourly rate / operation yield)`. Machine rates are GBP 25/hour; direct labour
is a simplified GBP 20/hour. Cost components are rounded to pence before
addition. Product standard costs use this same formula and reference selling
prices are cost divided by one minus the division target margin. Resale and
service costs are illustrative estimates, not BOM-derived. No overhead,
working-capital, freight conversion, process-specific scrap cascading, or
facility-specific wage premiums are calculated.

## Customers and suppliers

150 customers are allocated equally by count between UK, Europe and North
America by default, but seeded uneven demand weights sum precisely to regional
shares 45%, 35% and 20%. Their country, industry, credit terms, sensitivities,
preferences and weights are illustrative; names are identifiers, not real
companies. Weights represent shares of the company target, not realised sales
or binding division allocations.

The default 80 synthetic suppliers have UK, German and US currencies,
reliability, quality, terms, risk and material links. Each material has at
least one supplier; selected materials are deliberately single-source.
Materials are priced in GBP for comparability; supplier transaction currencies
are not used to translate these indicative costs. Prices and supplier-material
links are illustrative, not quote-level sourcing commitments.

`manufacturing.json` validates the seed, factory counts and sites, regional
weights and broad capacity assumptions. Product descriptions, category prices,
BOM recipes, workforce allocation, routes, and many commercial assumptions
are fixed constants in the seed module rather than configurable independently.
The CSV exporter supports products, materials, customers, suppliers,
supplier-materials, workforce, BOMs, routings and work centres. Its stable
identifier columns can be joined across files; exports are a selected planning
subset rather than full backup files.

## Commands

```powershell
enterprisesim init-db
enterprisesim seed
enterprisesim seed-manufacturing
enterprisesim validate-master-data
enterprisesim product-catalogue
enterprisesim bom-cost --sku SKU-001
enterprisesim work-centre-capacity
enterprisesim workforce-report
enterprisesim customer-concentration
enterprisesim supplier-dependencies
enterprisesim export-master-data --output products.csv
enterprisesim export-master-data --kind bom --output bom.csv
enterprisesim economic-ensemble --count 100
```

`validate-master-data` checks key counts, site headcounts, BOM units and
coverage. It is not a comprehensive engineering, credit or accounting control.
All schema tables are additive to Phase 1 and 2. See
[subledger design](subledger-design.md) before introducing opening details.
