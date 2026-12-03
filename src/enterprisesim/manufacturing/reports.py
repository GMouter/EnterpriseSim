"""Planning validation and indicative, non-posting calculations."""

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

import csv
from pathlib import Path

from enterprisesim.economics.definitions import BY_CODE
from enterprisesim.manufacturing.models import (
    BomLine, BomVersion, CustomerProfile, FactoryProfile, Material, ProductProfile,
    RoutingOperation, SupplierMaterial, SupplierProfile, WorkCentre, WorkforcePlan, CostCentre,
)
from enterprisesim.models import Product


def centre_capacity(centre: WorkCentre) -> Decimal:
    return (Decimal(centre.machine_count) * centre.shifts_per_day * centre.shift_hours
            * centre.days_per_year * (1 - centre.maintenance_fraction))


def bom_cost(session: Session, sku: str) -> Decimal:
    profile = session.scalar(select(ProductProfile).where(ProductProfile.sku == sku))
    if profile is None or profile.product_type != "manufactured":
        raise ValueError(f"manufactured product not found: {sku}")
    versions = session.scalars(select(BomVersion).where(BomVersion.product_id == profile.product_id)).all()
    if len(versions) != 1:
        raise ValueError("cost calculation currently requires exactly one BOM version")
    rows = session.execute(select(BomLine, Material).join(Material, Material.id == BomLine.material_id)
                           .where(BomLine.bom_id == versions[0].id)).all()
    if not rows:
        raise ValueError(f"BOM has no components: {sku}")
    total = Decimal(0)
    for line, material in rows:
        if line.unit != material.unit or material.currency_code != "GBP":
            raise ValueError("BOM units or currency do not match material costing requirements")
        total += line.quantity * material.purchase_price / (1 - line.scrap_rate)
    return total.quantize(Decimal(".01"))


def production_cost(session: Session, sku: str, labour_hour_rate: Decimal = Decimal("20")) -> dict[str, Decimal]:
    if labour_hour_rate <= 0:
        raise ValueError("labour hour rate must be positive")
    material_cost = bom_cost(session, sku)
    profile = session.scalar(select(ProductProfile).where(ProductProfile.sku == sku))
    operations = session.scalars(select(RoutingOperation).where(RoutingOperation.product_id == profile.product_id)
                                 .order_by(RoutingOperation.sequence)).all()
    if not operations:
        raise ValueError(f"no routing for {sku}")
    machine = labour = Decimal(0)
    for operation in operations:
        centre = session.get(WorkCentre, operation.work_centre_id)
        machine += (operation.machine_hours + operation.setup_hours / profile.batch_size) * centre.machine_hour_cost / operation.yield_fraction
        labour += (operation.labour_hours + operation.setup_hours / profile.batch_size) * labour_hour_rate / operation.yield_fraction
    machine = machine.quantize(Decimal(".01"))
    labour = labour.quantize(Decimal(".01"))
    return {"material": material_cost, "machine": machine,
            "labour": labour, "total": material_cost + machine + labour}


def export_master_data(session: Session, path: str | Path, kind: str) -> int:
    if kind == "products":
        query = (select(ProductProfile.sku, Product.name, ProductProfile.product_type, ProductProfile.unit,
                        ProductProfile.selling_price, ProductProfile.standard_cost, ProductProfile.target_margin)
                 .join(Product, Product.id == ProductProfile.product_id).order_by(ProductProfile.sku))
        headers = ("sku", "name", "product_type", "unit", "selling_price_gbp", "standard_cost_gbp", "target_margin")
    elif kind == "materials":
        query = select(Material.code, Material.description, Material.category, Material.unit, Material.purchase_price,
                       Material.currency_code, Material.lead_days, Material.economic_index).order_by(Material.code)
        headers = ("material_code", "description", "category", "unit", "purchase_price", "currency", "lead_days", "economic_index")
    elif kind == "customers":
        query = select(CustomerProfile.code, CustomerProfile.region, CustomerProfile.industry,
                       CustomerProfile.demand_weight, CustomerProfile.credit_limit).order_by(CustomerProfile.code)
        headers = ("customer_code", "region", "industry", "demand_weight", "credit_limit_gbp")
    elif kind == "suppliers":
        query = select(SupplierProfile.code, SupplierProfile.country, SupplierProfile.region,
                       SupplierProfile.reliability, SupplierProfile.quality, SupplierProfile.risk).order_by(SupplierProfile.code)
        headers = ("supplier_code", "country", "region", "reliability", "quality", "risk")
    elif kind == "supplier-materials":
        query = (select(SupplierProfile.code, Material.code)
                 .join(SupplierMaterial, SupplierMaterial.supplier_id == SupplierProfile.supplier_id)
                 .join(Material, Material.id == SupplierMaterial.material_id)
                 .order_by(SupplierProfile.code, Material.code))
        headers = ("supplier_code", "material_code")
    elif kind == "workforce":
        query = (select(CostCentre.code, WorkforcePlan.category, WorkforcePlan.headcount, WorkforcePlan.annual_salary,
                        WorkforcePlan.labour_type).join(WorkforcePlan, WorkforcePlan.cost_centre_id == CostCentre.id)
                 .order_by(CostCentre.code))
        headers = ("cost_centre", "job_category", "headcount", "annual_salary_gbp", "labour_type")
    elif kind == "bom":
        query = (select(ProductProfile.sku, BomVersion.version, Material.code, BomLine.quantity, BomLine.unit,
                        BomLine.scrap_rate, BomVersion.effective_from, BomVersion.effective_to)
                 .join(BomVersion, BomVersion.product_id == ProductProfile.product_id)
                 .join(BomLine, BomLine.bom_id == BomVersion.id)
                 .join(Material, Material.id == BomLine.material_id)
                 .order_by(ProductProfile.sku, BomVersion.version, Material.code))
        headers = ("sku", "version", "material_code", "quantity", "unit", "scrap_rate", "effective_from", "effective_to")
    elif kind == "routings":
        query = (select(ProductProfile.sku, RoutingOperation.sequence, WorkCentre.code, RoutingOperation.operation,
                        RoutingOperation.setup_hours, RoutingOperation.machine_hours, RoutingOperation.labour_hours,
                        RoutingOperation.yield_fraction, RoutingOperation.skill)
                 .join(RoutingOperation, RoutingOperation.product_id == ProductProfile.product_id)
                 .join(WorkCentre, WorkCentre.id == RoutingOperation.work_centre_id)
                 .order_by(ProductProfile.sku, RoutingOperation.sequence))
        headers = ("sku", "sequence", "work_centre", "operation", "setup_hours", "machine_hours_per_unit",
                   "labour_hours_per_unit", "yield_fraction", "skill")
    elif kind == "work-centres":
        query = select(WorkCentre.code, WorkCentre.name, WorkCentre.machine_count, WorkCentre.shifts_per_day,
                       WorkCentre.shift_hours, WorkCentre.days_per_year, WorkCentre.maintenance_fraction,
                       WorkCentre.machine_hour_cost).order_by(WorkCentre.code)
        headers = ("work_centre", "name", "machine_count", "shifts_per_day", "shift_hours",
                   "days_per_year", "maintenance_fraction", "machine_hour_cost_gbp")
    else:
        raise ValueError(f"unknown master data export: {kind}")
    rows = session.execute(query).all()
    if not rows:
        raise ValueError(f"no {kind} found; seed manufacturing data first")
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)
    return len(rows)


def validate_master_data(session: Session) -> dict[str, object]:
    profiles = session.scalars(select(FactoryProfile)).all()
    if len(profiles) != 2 or sum(p.employees for p in profiles) != 350:
        raise ValueError("factory headcount must reconcile to 350")
    for profile in profiles:
        total = session.scalar(select(func.sum(WorkforcePlan.headcount)).join(CostCentre)
                               .where(CostCentre.facility_id == profile.facility_id))
        if total != profile.employees:
            raise ValueError(f"workforce does not reconcile for factory {profile.code}")
    products = session.scalars(select(ProductProfile)).all()
    if len(products) != 25:
        raise ValueError("expected 25 product profiles")
    for product in products:
        operations = session.scalars(select(RoutingOperation).where(RoutingOperation.product_id == product.product_id)
                                     .order_by(RoutingOperation.sequence)).all()
        if product.product_type == "manufactured":
            bom_cost(session, product.sku)
            if not operations or any(session.get(WorkCentre, op.work_centre_id).facility_id != product.facility_id for op in operations):
                raise ValueError(f"invalid routing for {product.sku}")
        elif operations or session.scalar(select(BomVersion.id).where(BomVersion.product_id == product.product_id)):
            raise ValueError(f"non-manufactured product has production data: {product.sku}")
    materials = session.scalars(select(Material)).all()
    if not 50 <= len(materials) <= 80:
        raise ValueError("expected 50-80 materials")
    for material in materials:
        if material.economic_index not in BY_CODE:
            raise ValueError(f"invalid material index: {material.code}")
        if not session.scalar(select(SupplierMaterial.supplier_id).where(SupplierMaterial.material_id == material.id)):
            raise ValueError(f"material has no supplier: {material.code}")
    customer_profiles = session.scalars(select(CustomerProfile)).all()
    supplier_profiles = session.scalars(select(SupplierProfile)).all()
    if not customer_profiles or not supplier_profiles:
        raise ValueError("customers and suppliers must be seeded")
    weights = {}
    for customer in customer_profiles:
        weights[customer.region] = weights.get(customer.region, Decimal(0)) + customer.demand_weight
    if sum(weights.values()) != 1:
        raise ValueError("customer weights do not sum to one")
    return {"factories": len(profiles), "employees": sum(p.employees for p in profiles),
            "products": len(products), "materials": len(materials), "customers": len(customer_profiles),
            "suppliers": len(supplier_profiles), "regional_weights": {k: str(v) for k, v in weights.items()}}
