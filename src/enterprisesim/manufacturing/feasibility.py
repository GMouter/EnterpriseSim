"""Reference-volume feasibility audit; no operational records are created."""

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.models import (
    BomLine, BomVersion, CostCentre, FactoryProfile, Material, ProductProfile,
    RoutingOperation, WorkCentre, WorkforcePlan,
)
from enterprisesim.manufacturing.reports import centre_capacity, production_cost
from enterprisesim.models import Company, Product, ProductDivision

D = Decimal


def feasibility_audit(session: Session, company_name: str, *, practical_utilisation: Decimal = D("0.85"),
                      working_weeks: Decimal = D("46")) -> dict[str, object]:
    """Illustrative equal-revenue split within each division, not a forecast."""
    if not D(0) < practical_utilisation <= D(1) or not D(0) < working_weeks <= D(52):
        raise ValueError("practical utilisation and working weeks are outside valid ranges")
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    divisions = session.scalars(select(ProductDivision).where(ProductDivision.company_id == company.id)).all()
    if not divisions:
        raise ValueError("no product divisions found")
    required_machine: defaultdict[int, Decimal] = defaultdict(Decimal)
    required_labour: defaultdict[int, Decimal] = defaultdict(Decimal)
    material_quantities: defaultdict[str, Decimal] = defaultdict(Decimal)
    product_rows = []
    standard_cost_total = D(0)
    material_total = D(0)
    target_total = D(0)
    for division in divisions:
        rows = session.execute(select(Product, ProductProfile).join(ProductProfile)
                               .where(Product.division_id == division.id, ProductProfile.active.is_(True))
                               .order_by(ProductProfile.sku)).all()
        if not rows:
            raise ValueError(f"division has no active products: {division.name}")
        share = division.annual_revenue_target / len(rows)
        target_total += division.annual_revenue_target
        for product, profile in rows:
            if profile.selling_price <= 0:
                raise ValueError(f"invalid reference price: {profile.sku}")
            volume = share / profile.selling_price
            standard_cost_total += volume * profile.standard_cost
            row: dict[str, object] = {
                "sku": profile.sku, "division": division.name, "product_type": profile.product_type,
                "reference_price_gbp": str(profile.selling_price),
                "allocated_revenue_gbp": str(share), "reference_units": float(volume),
                "standard_cost_gbp": str(profile.standard_cost),
                "standard_margin": float((profile.selling_price - profile.standard_cost) / profile.selling_price),
            }
            if profile.product_type == "manufactured":
                costs = production_cost(session, profile.sku)
                material_total += volume * costs["material"]
                if costs["total"] != profile.standard_cost:
                    raise ValueError(f"standard cost does not match BOM and routing: {profile.sku}")
                boms = session.scalars(select(BomVersion).where(BomVersion.product_id == product.id)).all()
                if len(boms) != 1:
                    raise ValueError(f"expected exactly one BOM: {profile.sku}")
                operations = session.scalars(select(RoutingOperation).where(RoutingOperation.product_id == product.id)
                                             .order_by(RoutingOperation.sequence)).all()
                if not operations:
                    raise ValueError(f"missing routing: {profile.sku}")
                cumulative_yield = D(1)
                for operation in operations:
                    cumulative_yield *= operation.yield_fraction
                for line, material in session.execute(select(BomLine, Material).join(Material)
                                                      .where(BomLine.bom_id == boms[0].id)):
                    if line.unit != material.unit:
                        raise ValueError(f"BOM unit mismatch: {profile.sku}")
                    material_quantities[f"{material.code} ({material.unit})"] += volume * line.quantity / (1 - line.scrap_rate) / cumulative_yield
                downstream_yield = D(1)
                for operation in reversed(operations):
                    downstream_yield *= operation.yield_fraction
                    centre = session.get(WorkCentre, operation.work_centre_id)
                    if centre is None or centre.facility_id != profile.facility_id:
                        raise ValueError(f"invalid work centre for {profile.sku}")
                    machine = volume * (operation.machine_hours + operation.setup_hours / profile.batch_size) / downstream_yield
                    labour = volume * (operation.labour_hours + operation.setup_hours / profile.batch_size) / downstream_yield
                    required_machine[centre.id] += machine
                    required_labour[centre.facility_id] += labour
            product_rows.append(row)
    if target_total != company.annual_revenue_target:
        raise ValueError("division revenue targets do not sum to company target")
    factory_rows = []
    labour_costs: defaultdict[str, Decimal] = defaultdict(Decimal)
    for plan, centre in session.execute(select(WorkforcePlan, CostCentre).join(CostCentre)):
        if session.get(FactoryProfile, centre.facility_id) is None:
            continue
        labour_costs[plan.labour_type] += plan.annual_salary * plan.headcount * (1 + plan.employer_fraction)
    factories = session.scalars(select(FactoryProfile)).all()
    for factory in factories:
        plans = session.scalars(select(WorkforcePlan).join(CostCentre)
                                .where(CostCentre.facility_id == factory.facility_id,
                                       WorkforcePlan.labour_type == "direct")).all()
        available = sum((D(p.headcount) * p.weekly_hours * working_weeks for p in plans), D(0))
        practical = available * practical_utilisation
        required = required_labour[factory.facility_id]
        factory_rows.append({"factory": factory.code, "direct_labour_hours_required": float(required),
                             "direct_labour_hours_theoretical": float(available),
                             "direct_labour_hours_practical": float(practical),
                             "direct_labour_utilisation": float(required / practical) if practical else None})
    centres = []
    for centre in session.scalars(select(WorkCentre).order_by(WorkCentre.code)):
        theoretical = (D(centre.machine_count) * centre.shifts_per_day * centre.shift_hours * centre.days_per_year)
        after_maintenance = centre_capacity(centre)
        practical = after_maintenance * practical_utilisation
        required = required_machine[centre.id]
        centres.append({"code": centre.code, "required_hours": float(required),
                        "theoretical_hours": float(theoretical),
                        "after_maintenance_hours": float(after_maintenance),
                        "practical_hours": float(practical),
                        "practical_utilisation": float(required / practical) if practical else None})
    return {
        "allocation": "equal revenue within each division; fractional annual volumes",
        "yield_method": "cascaded downstream yields; materials assumed consumed before first operation",
        "cost_warning": "standard costs use legacy non-cascaded yields; not recalculated",
        "practical_utilisation_assumption": str(practical_utilisation),
        "working_weeks_assumption": str(working_weeks),
        "target_revenue_gbp": str(target_total),
        "product_standard_cost_gbp": str(standard_cost_total.quantize(D(".01"))),
        "manufactured_material_cost_gbp": str(material_total.quantize(D(".01"))),
        "indicative_gross_margin": float((target_total - standard_cost_total) / target_total),
        "annual_employer_labour_cost_gbp": {key: str(value.quantize(D(".01"))) for key, value in labour_costs.items()},
        "products": product_rows, "work_centres": centres, "factories": factory_rows,
        "material_requirements": {key: float(value) for key, value in sorted(material_quantities.items())},
    }
