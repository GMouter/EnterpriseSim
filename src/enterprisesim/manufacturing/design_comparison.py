"""Hypothetical design comparison, independent of production master records."""

from collections import defaultdict
import hashlib

import numpy as np
from scipy.optimize import linprog
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.design_config import DesignConfig, Operation
from enterprisesim.manufacturing.models import (
    BomLine, BomVersion, CostCentre, FactoryProfile, Material, ProductProfile,
    RoutingOperation, WorkCentre, WorkforcePlan,
)
from enterprisesim.models import Company, Product, ProductDivision


def operation_inputs(operations: list[Operation], batch_size: int) -> list[tuple[float, float]]:
    """Hours per good finished unit, including downstream yield losses."""
    downstream = 1.0
    result = []
    for operation in reversed(operations):
        downstream *= operation.yield_fraction
        setup = operation.setup_hours / batch_size
        result.append(((operation.machine_hours + setup) / downstream,
                       (operation.labour_hours + setup) / downstream))
    return list(reversed(result))


def product_operations(session: Session, config: DesignConfig, design_name: str,
                       product: Product, profile: ProductProfile, division: ProductDivision) -> list[Operation]:
    design = config.designs[design_name]
    if design.mode != "original":
        if division.name not in config.designs["revised"].routes:
            raise ValueError(f"missing route for {division.name}")
        operations = config.designs["revised"].routes[division.name]
    else:
        operations = []
        for op in session.scalars(select(RoutingOperation).where(RoutingOperation.product_id == product.id)
                                  .order_by(RoutingOperation.sequence)):
            centre = session.get(WorkCentre, op.work_centre_id)
            if centre is None or centre.facility_id != profile.facility_id:
                raise ValueError("routing work centre belongs to another facility")
            operations.append(Operation(centre=centre.code[-3:], machine_hours=float(op.machine_hours),
                                        labour_hours=float(op.labour_hours), setup_hours=float(op.setup_hours),
                                        yield_fraction=float(op.yield_fraction)))
    if not operations:
        raise ValueError(f"missing route for {profile.sku}")
    return operations


def outsourced_operation_units(operations: list[Operation], index: int) -> float:
    return 1.0 / float(np.prod([op.yield_fraction for op in operations[index:]]))


def compare_designs(session: Session, company_name: str, config: DesignConfig) -> dict:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    factories = {p.facility_id: p.code for p in session.scalars(select(FactoryProfile))}
    centres = {c.code: c for c in session.scalars(select(WorkCentre))}
    if set(centres) != {f"{s}-WC{i}" for s in ("A", "B") for i in range(1, 4)}:
        raise ValueError("expected six planning work centres")
    rows = session.execute(select(Product, ProductProfile, ProductDivision)
                           .join(ProductProfile, ProductProfile.product_id == Product.id)
                           .join(ProductDivision, ProductDivision.id == Product.division_id)
                           .where(ProductDivision.company_id == company.id, ProductProfile.active.is_(True))
                           .order_by(ProductProfile.sku)).all()
    if not rows:
        raise ValueError("no products found")
    counts: dict[str, int] = defaultdict(int)
    for _, _, division in rows:
        counts[division.name] += 1
    targets = {division.name: float(division.annual_revenue_target) for _, _, division in rows}
    prices = np.array([float(profile.selling_price) for _, profile, _ in rows])
    max_units = np.array([float(division.annual_revenue_target) / counts[division.name] / float(profile.selling_price)
                          for _, profile, division in rows])
    if abs(sum(targets.values()) - float(company.annual_revenue_target)) > 0.01:
        raise ValueError("division targets do not reconcile")
    labour_capacity = defaultdict(float)
    salaries = defaultdict(float)
    for workforce, centre in session.execute(select(WorkforcePlan, CostCentre).join(CostCentre)):
        if centre.facility_id not in factories:
            continue
        salary = workforce.headcount * float(workforce.annual_salary) * (1 + float(workforce.employer_fraction))
        salaries[workforce.labour_type] += salary
        if workforce.labour_type == "direct":
            labour_capacity[factories[centre.facility_id]] += (
                workforce.headcount * float(workforce.weekly_hours) * config.working_weeks * config.practical_utilisation)
    result = {}
    centre_codes = sorted(centres)
    for name, design in config.designs.items():
        machine_matrix = np.zeros((len(centre_codes), len(rows)))
        labour_matrix = np.zeros((2, len(rows)))
        material_cost = np.zeros(len(rows))
        purchased_cost = np.zeros(len(rows))
        nonmanufactured_cost = np.zeros(len(rows))
        outsourced = np.zeros(len(rows))
        outsourced_units = np.zeros(len(rows))
        baseline_cost = np.array([float(p.standard_cost) for _, p, _ in rows])
        for i, (product, profile, division) in enumerate(rows):
            if profile.product_type != "manufactured":
                nonmanufactured_cost[i] = baseline_cost[i]
                continue
            site = factories.get(profile.facility_id)
            if site not in {"A", "B"}:
                raise ValueError(f"unknown factory for {profile.sku}")
            bom = session.scalar(select(BomVersion).where(BomVersion.product_id == product.id))
            if bom is None:
                raise ValueError(f"BOM missing for {profile.sku}")
            lines = session.execute(select(BomLine, Material).join(Material)
                                    .where(BomLine.bom_id == bom.id)).all()
            if not lines:
                raise ValueError(f"BOM lines missing for {profile.sku}")
            operations = product_operations(session, config, name, product, profile, division)
            all_yield = float(np.prod([op.yield_fraction for op in operations]))
            for line, material in lines:
                if line.unit != material.unit or material.currency_code != "GBP":
                    raise ValueError(f"invalid material unit or currency for {profile.sku}")
                cost = float(line.quantity) * float(material.purchase_price) / (1 - float(line.scrap_rate)) / all_yield
                if material.category in {"Steel", "Aluminium", "Castings"}:
                    material_cost[i] += cost
                else:
                    purchased_cost[i] += cost
            for operation_index, (operation, (machine, labour)) in enumerate(zip(operations, operation_inputs(operations, profile.batch_size))):
                code = f"{site}-{operation.centre}"
                if operation.centre in design.outsourced_centres:
                    units_out = outsourced_operation_units(operations, operation_index)
                    outsourced[i] += design.outsourced_cost_per_unit * units_out
                    outsourced_units[i] += units_out
                    continue
                machine_matrix[centre_codes.index(code), i] += machine
                labour_matrix[0 if site == "A" else 1, i] += labour
        capacities = []
        acquisition = 0.0
        replacement = 0.0
        for code in centre_codes:
            centre = centres[code]
            count = centre.machine_count if design.mode == "original" else design.centres[code]
            capacities.append(count * centre.shifts_per_day * float(centre.shift_hours) * centre.days_per_year *
                              (1 - float(centre.maintenance_fraction)) * config.practical_utilisation)
            replacement += count * config.machine_replacement_gbp
            acquisition += max(0, count - centre.machine_count) * config.machine_replacement_gbp
        matrix = np.vstack([machine_matrix, labour_matrix])
        available = np.array(capacities + [labour_capacity["A"], labour_capacity["B"]])
        required = matrix @ max_units
        nonzero = required > 0
        scale = min(1.0, float(np.min(available[nonzero] / required[nonzero])))
        constraints = [*matrix]
        limits = list(available)
        for division, target in targets.items():
            division_prices = np.array([float(p.selling_price) if d.name == division else 0
                                        for _, p, d in rows])
            # Bounds apply to the share of total revenue, not absolute target amounts.
            share = target / float(company.annual_revenue_target)
            constraints.append(division_prices - config.division_max_fraction * share * prices)
            limits.append(0)
            constraints.append(config.division_min_fraction * share * prices - division_prices)
            limits.append(0)
        optimization = linprog(-prices, A_ub=np.asarray(constraints), b_ub=np.asarray(limits),
                               bounds=[(0, v) for v in max_units], method="highs")
        if not optimization.success:
            raise ValueError(f"optimization failed for {name}: {optimization.message}")
        units = optimization.x
        usage = matrix @ units
        revenue = float(prices @ units)
        variable_machine = sum(float(centres[code].machine_hour_cost) * float(machine_matrix[i] @ units)
                               for i, code in enumerate(centre_codes))
        result[name] = {
            "description": design.description,
            "fixed_mix_feasible_revenue": float(prices @ max_units) * scale,
            "optimized_revenue": revenue,
            "optimization_objective": "revenue, not contribution; capped by product reference demand",
            "product_mix_units": {p.sku: float(units[i]) for i, (_, p, _) in enumerate(rows)},
            "work_centres": {code: {"capacity_hours": capacities[i], "reference_hours": float(required[i]),
                                    "optimized_hours": float(usage[i])} for i, code in enumerate(centre_codes)},
            "labour": {site: {"capacity_hours": float(available[6+i]), "reference_hours": float(required[6+i]),
                              "optimized_hours": float(usage[6+i])} for i, site in enumerate(("A", "B"))},
            "machine_replacement_cost_gbp": replacement, "incremental_machine_acquisition_gbp": acquisition,
            "direct_material_gbp": float(material_cost @ units),
            "purchased_components_gbp": float(purchased_cost @ units),
            "resale_service_standard_cost_gbp": float(nonmanufactured_cost @ units),
            "outsourcing_cost_gbp": float(outsourced @ units),
            "outsourced_operation_units": float(outsourced_units @ units),
            "machine_rate_cost_gbp": variable_machine,
            "annual_workforce_cost_gbp": dict(salaries),
            "optimized_division_revenue_gbp": {
                division: float(sum(prices[i] * units[i] for i, (_, _, d) in enumerate(rows) if d.name == division))
                for division in targets
            },
            "gross_margin": None, "ebitda": None,
        }
    return {"config_version": config.version,
            "config_sha256": hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest(),
            "designs": result}
