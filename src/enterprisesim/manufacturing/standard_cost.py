"""Synthetic planning costs against the selected manufacturing revision."""

from collections import defaultdict
from decimal import Decimal
from math import prod

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.active import resolve
from enterprisesim.manufacturing.design_comparison import compare_designs, operation_inputs, outsourced_operation_units, product_operations
from enterprisesim.manufacturing.models import BomLine, BomVersion, CostCentre, FactoryProfile, Material, ProductProfile, WorkCentre, WorkforcePlan
from enterprisesim.models import Company, Product, ProductDivision

D = Decimal
ZERO = D("0")


class StandardCostCalculator:
    """Cost manufactured units using active routes; never posts accounting entries."""

    def __init__(self, session: Session, company_name: str):
        self.session = session
        self.company_name = company_name
        self.revision, self.snapshot = resolve(session, company_name)
        self.config = self.snapshot.design_config
        self.policy = self.snapshot.cost_policy
        self.design = self.config.designs[self.snapshot.design_name]
        self.company = session.scalar(select(Company).where(Company.name == company_name))
        self.factories = {f.facility_id: f.code for f in session.scalars(select(FactoryProfile))}
        self.centres = {c.code: c for c in session.scalars(select(WorkCentre))}
        self.payroll = defaultdict(Decimal)
        self.direct_by_site = defaultdict(Decimal)
        self.labour_capacity = defaultdict(Decimal)
        for plan, costcentre in session.execute(select(WorkforcePlan, CostCentre).join(CostCentre)):
            site = self.factories.get(costcentre.facility_id)
            if site is None:
                continue
            if plan.labour_type not in {"direct", "indirect", "administrative"}:
                raise ValueError(f"unrecognized payroll category: {plan.labour_type}")
            pay = D(plan.headcount) * plan.annual_salary * (1 + plan.employer_fraction)
            self.payroll[plan.labour_type] += pay
            if plan.labour_type == "direct":
                self.direct_by_site[site] += pay
                self.labour_capacity[site] += (D(plan.headcount) * plan.weekly_hours *
                                               D(str(self.config.working_weeks)) * D(str(self.config.practical_utilisation)))
        self.capacity = {}
        for code, centre in self.centres.items():
            count = centre.machine_count if self.design.mode == "original" else self.design.centres[code]
            self.capacity[code] = (D(count) * centre.shifts_per_day * centre.shift_hours * centre.days_per_year *
                                   (1 - centre.maintenance_fraction) * D(str(self.config.practical_utilisation)))
        normal_hours = sum(self.capacity.values(), ZERO) * self.policy.normal_capacity_fraction
        if normal_hours <= 0 or any(self.labour_capacity[site] <= 0 for site in ("A", "B")):
            raise ValueError("normal machine and direct labour capacity must be positive")
        self.overhead_pool = self.payroll["indirect"] + self.policy.fixed_manufacturing_overhead_excluding_payroll_gbp
        self.overhead_rate = self.overhead_pool / normal_hours
        self.depreciation_rate = self.policy.annual_manufacturing_depreciation_gbp / normal_hours

    def calculate(self, sku: str) -> dict:
        row = self.session.execute(
            select(Product, ProductProfile, ProductDivision).join(ProductProfile).join(ProductDivision)
            .where(ProductProfile.sku == sku, ProductDivision.company_id == self.company.id,
                   ProductProfile.active.is_(True))
        ).one_or_none()
        if row is None:
            raise ValueError(f"active product not found: {sku}")
        product, profile, division = row
        if profile.product_type != "manufactured":
            raise ValueError(f"standard manufacturing cost unavailable for {profile.product_type}: {sku}")
        site = self.factories.get(profile.facility_id)
        if site not in self.labour_capacity:
            raise ValueError(f"missing production labour capacity for {sku}")
        operations = product_operations(self.session, self.config, self.snapshot.design_name, product, profile, division)
        total_yield = D(str(prod(op.yield_fraction for op in operations)))
        versions = self.session.scalars(select(BomVersion).where(BomVersion.product_id == product.id)).all()
        if len(versions) != 1:
            raise ValueError(f"expected exactly one BOM for {sku}")
        lines = self.session.execute(select(BomLine, Material).join(Material).where(BomLine.bom_id == versions[0].id)).all()
        if not lines:
            raise ValueError(f"BOM lines missing for {sku}")
        components = defaultdict(Decimal)
        for line, material in lines:
            if line.unit != material.unit or material.currency_code != "GBP":
                raise ValueError(f"invalid material unit or currency for {sku}")
            category = "raw_materials" if material.category in {"Steel", "Aluminium", "Castings"} else "purchased_components"
            components[category] += line.quantity * material.purchase_price / (1 - line.scrap_rate) / total_yield
        operations_report = []
        internal_hours = labour_hours = external_units = ZERO
        for index, (operation, hours) in enumerate(zip(operations, operation_inputs(operations, profile.batch_size))):
            external = operation.centre in self.design.outsourced_centres
            machine, labour = (D(str(v)) for v in hours)
            quantity = D(str(outsourced_operation_units(operations, index))) if external else ZERO
            operations_report.append({"centre": f"{site}-{operation.centre}", "source": "outsourced" if external else "internal",
                                      "machine_hours_per_good_unit": ZERO if external else machine,
                                      "labour_hours_per_good_unit": ZERO if external else labour,
                                      "outsourced_units_per_good_unit": quantity})
            if external:
                external_units += quantity
            else:
                internal_hours += machine
                labour_hours += labour
        components["outsourced_processing"] = external_units * D(str(self.design.outsourced_cost_per_unit))
        components["direct_production_labour"] = labour_hours * self.direct_by_site[site] / self.labour_capacity[site]
        components["variable_machine_operating_cost"] = internal_hours * self.policy.variable_machine_gbp_per_hour
        components["fixed_manufacturing_overhead"] = internal_hours * self.overhead_rate
        components["manufacturing_depreciation"] = internal_hours * self.depreciation_rate
        return {"sku": sku, "configuration_version": self.revision.version, "site": site,
                "operations": operations_report, "components_gbp": dict(components),
                "inventory_standard_cost_gbp": sum(components.values(), ZERO),
                "selling_admin_included": False}

    def annual_report(self) -> dict:
        feasibility = compare_designs(self.session, self.company_name, self.config)["designs"][self.snapshot.design_name]
        totals = defaultdict(Decimal)
        direct_absorbed = defaultdict(Decimal)
        for sku, quantity in feasibility["product_mix_units"].items():
            profile = self.session.scalar(select(ProductProfile).where(ProductProfile.sku == sku))
            if profile.product_type != "manufactured":
                continue
            cost = self.calculate(sku)
            for key, value in cost["components_gbp"].items():
                totals[key] += value * D(str(quantity))
            direct_absorbed[cost["site"]] += cost["components_gbp"]["direct_production_labour"] * D(str(quantity))
        absorbed = sum(direct_absorbed.values(), ZERO)
        total_direct = self.payroll["direct"]
        if absorbed > total_direct + D(".01"):
            raise ValueError("direct payroll absorption exceeds practical capacity")
        overhead_absorbed = totals["fixed_manufacturing_overhead"]
        depreciation_absorbed = totals["manufacturing_depreciation"]
        return {
            "configuration_version": self.revision.version, "sha256": self.revision.digest,
            "feasibility": feasibility, "manufactured_cost_components_gbp": dict(totals),
            "payroll_gbp": {"direct_total": total_direct, "direct_absorbed": absorbed,
                            "direct_idle": total_direct - absorbed, "indirect_manufacturing": self.payroll["indirect"],
                            "selling_admin": self.payroll["administrative"],
                            "total": sum(self.payroll.values(), ZERO)},
            "fixed_overhead_pool_gbp": self.overhead_pool,
            "fixed_overhead_absorbed_gbp": overhead_absorbed,
            "fixed_overhead_unabsorbed_gbp": max(ZERO, self.overhead_pool - overhead_absorbed),
            "fixed_overhead_overabsorbed_gbp": max(ZERO, overhead_absorbed - self.overhead_pool),
            "depreciation_pool_gbp": self.policy.annual_manufacturing_depreciation_gbp,
            "depreciation_absorbed_gbp": depreciation_absorbed,
            "depreciation_unabsorbed_gbp": max(ZERO, self.policy.annual_manufacturing_depreciation_gbp - depreciation_absorbed),
            "depreciation_overabsorbed_gbp": max(ZERO, depreciation_absorbed - self.policy.annual_manufacturing_depreciation_gbp),
            "selling_admin_other_gbp": self.policy.other_selling_admin_gbp,
            "gross_margin": None, "ebitda": None,
        }
