"""Reproducible, conflict-detecting planning data seeding."""

import random
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.config import CompanyConfig
from enterprisesim.economics.definitions import BY_CODE
from enterprisesim.manufacturing.config import ManufacturingConfig
from enterprisesim.manufacturing.models import (
    BomLine, BomVersion, CostCentre, CustomerProfile, FactoryProfile, Material, ProductProfile,
    RoutingOperation, SupplierMaterial, SupplierProfile, WorkCentre, WorkforcePlan,
)
from enterprisesim.models import Company, Customer, Department, Facility, Product, ProductDivision, Supplier
from enterprisesim.seed import _ensure

D = Decimal

PRODUCTS = {
    "Industrial pumps": ("A", D(".30"), ["Centrifugal transfer pump", "High-pressure process pump", "Slurry handling pump", "Chemical dosing pump", "Multistage feed pump", "Submersible drainage pump"]),
    "Hydraulic systems": ("A", D(".32"), ["Compact power unit", "Heavy-duty power unit", "Mobile hydraulic pack", "Servo hydraulic module", "Custom valve manifold"]),
    "Precision components": ("B", D(".28"), ["Precision drive shaft", "Pump impeller", "Valve body", "Bearing housing", "Machined coupling", "Precision gear"]),
    "Industrial control systems": ("B", D(".35"), ["Pump control panel", "Motor drive panel", "Hydraulic control panel", "Remote monitoring controller"]),
    "Spare parts and servicing": ("A", D(".42"), ["Replacement seal kit", "Replacement bearing kit", "On-site inspection service", "Pump overhaul service"]),
}

BOM_CATEGORIES = {
    "Industrial pumps": (2, 3, 4, 7, 11),
    "Hydraulic systems": (0, 3, 6, 7, 11),
    "Precision components": (0, 1, 3, 5, 11),
    "Industrial control systems": (1, 8, 9, 10, 11),
    "Spare parts and servicing": (3, 4, 5, 11),
}

CATEGORIES = [
    ("Steel", "kg", "steel_index", D("2.80")),
    ("Aluminium", "kg", "aluminium_index", D("4.50")),
    ("Castings", "each", "steel_index", D("80")),
    ("Bearings", "each", "steel_index", D("35")),
    ("Seals", "each", "electronics_index", D("12")),
    ("Fasteners", "each", "steel_index", D("1.20")),
    ("Hydraulic components", "each", "steel_index", D("90")),
    ("Electric motors", "each", "electronics_index", D("200")),
    ("Electronic components", "each", "electronics_index", D("18")),
    ("Sensors", "each", "electronics_index", D("45")),
    ("Control boards", "each", "electronics_index", D("110")),
    ("Packaging", "each", "freight_index", D("8")),
]

DEPARTMENTS = [
    ("Manufacturing", 105, 65, "direct", "Production operator", "machining", 32000),
    ("Engineering", 22, 18, "indirect", "Engineer", "engineering", 44000),
    ("Supply chain", 10, 7, "indirect", "Buyer", "procurement", 35000),
    ("Warehousing", 12, 8, "indirect", "Warehouse operator", "warehousing", 29000),
    ("Quality control", 12, 9, "indirect", "Inspector", "quality", 33000),
    ("Maintenance", 12, 9, "indirect", "Technician", "maintenance", 36000),
    ("Sales and service", 10, 7, "administrative", "Sales specialist", "sales", 39000),
    ("Finance and administration", 8, 6, "administrative", "Administrator", "finance", 34000),
    ("Human resources", 6, 4, "administrative", "HR specialist", "HR", 35000),
    ("IT", 5, 4, "administrative", "IT specialist", "IT", 40000),
    ("Administration", 8, 3, "administrative", "Administrator", "administration", 30000),
]


def _d(value: float | int | str) -> Decimal:
    return D(str(value))


def seed_manufacturing(session: Session, company_config: CompanyConfig, config: ManufacturingConfig) -> None:
    """Insert a whole planning dataset or reject conflicts atomically."""
    rng = random.Random(config.seed)
    headcounts = {factory.code: factory.employees for factory in config.factories}
    if sum(row[1] for row in DEPARTMENTS) != headcounts["A"] or sum(row[2] for row in DEPARTMENTS) != headcounts["B"]:
        raise ValueError("workforce assumptions do not match configured factory headcount")
    if not all(index in BY_CODE for _, _, index, _ in CATEGORIES):
        raise ValueError("material index mapping is invalid")
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_config.name))
        if company is None:
            raise ValueError("seed the company before manufacturing data")
        factories = {}
        for item in config.factories:
            facility = session.scalar(select(Facility).where(Facility.company_id == company.id, Facility.name == item.placeholder))
            if facility is None or facility.location != company_config.headquarters:
                raise ValueError(f"existing facility is missing or modified: {item.placeholder}")
            _ensure(session, FactoryProfile, {"facility_id": facility.id},
                    {"code": item.code, "location": item.location, "employees": item.employees})
            factories[item.code] = facility
        divisions = {item.name: item for item in session.scalars(select(ProductDivision).where(ProductDivision.company_id == company.id))}
        if set(divisions) != set(PRODUCTS):
            raise ValueError("company divisions differ from manufacturing assumptions")
        for row in DEPARTMENTS:
            name, a, b, labour_type, category, skill, salary = row
            dept = _ensure(session, Department, {"company_id": company.id, "name": name}, {})
            for factory, headcount in (("A", a), ("B", b)):
                cc = _ensure(session, CostCentre, {"facility_id": factories[factory].id, "department_id": dept.id},
                             {"code": f"{factory}-{DEPARTMENTS.index(row)+1:02}"})
                _ensure(session, WorkforcePlan, {"cost_centre_id": cc.id}, {
                    "category": category, "headcount": headcount, "annual_salary": D(salary),
                    "employer_fraction": _d(config.employer_fraction), "weekly_hours": D("37.5"),
                    "shifts": "two" if labour_type == "direct" else "day", "skill": skill, "labour_type": labour_type,
                })
        centres = {}
        for factory in ("A", "B"):
            for n, operation in enumerate(("Machining", "Assembly", "Testing"), 1):
                centre = _ensure(session, WorkCentre, {"code": f"{factory}-WC{n}"},
                                 {"facility_id": factories[factory].id, "name": operation, "machine_count": 4,
                                  "shifts_per_day": 2, "shift_hours": D("7.5"), "days_per_year": config.annual_working_days,
                                  "maintenance_fraction": _d(config.maintenance_fraction), "operators_per_shift": 4,
                                  "machine_hour_cost": D("25")})
                centres[(factory, operation)] = centre
        materials = []
        for n, (category, unit, index, price) in enumerate(CATEGORIES):
            for variant in range(5):
                material = _ensure(session, Material, {"code": f"MAT-{n * 5 + variant + 1:03}"}, {
                    "description": f"{category} grade {variant + 1}", "category": category, "unit": unit,
                    "purchase_price": (price * (D("1") + D(variant) / D("10"))).quantize(D(".01")),
                    "currency_code": "GBP", "lead_days": 14 + n, "minimum_order": D("10"),
                    "safety_stock": D("20"), "economic_index": index,
                    "storage": "Dry, controlled storage" if category in {"Electronic components", "Sensors", "Control boards"} else "Dry covered storage",
                })
                materials.append(material)
        suppliers = []
        regions = [("United Kingdom", "UK", "GBP"), ("Germany", "Europe", "EUR"), ("United States", "North America", "USD")]
        for i in range(config.suppliers):
            country, region, currency = regions[i % len(regions)]
            supplier = _ensure(session, Supplier, {"company_id": company.id, "name": f"Fictional Vendor {i+1:03}"}, {"currency_code": currency})
            _ensure(session, SupplierProfile, {"supplier_id": supplier.id}, {
                "code": f"SUP-{i+1:03}", "country": country, "region": region, "payment_days": 30,
                "credit_terms": "Net 30", "lead_days": 14 + i % 21,
                "reliability": D("0.90") + D(i % 9) / D(100), "quality": D("0.92") + D(i % 7) / D(100),
                "minimum_order": D("10"), "risk": ("low", "medium", "high")[i % 3],
                "index_sensitivity": D("0.8"),
            })
            suppliers.append(supplier)
        for i, material in enumerate(materials):
            _ensure(session, SupplierMaterial, {"supplier_id": suppliers[i % len(suppliers)].id, "material_id": material.id}, {})
            if i % 4:
                _ensure(session, SupplierMaterial, {"supplier_id": suppliers[(i + 1) % len(suppliers)].id, "material_id": material.id}, {})
        for i in range(len(materials), len(suppliers)):
            _ensure(session, SupplierMaterial,
                    {"supplier_id": suppliers[i].id, "material_id": materials[(i - len(materials)) % len(materials)].id}, {})
        regions = [("United Kingdom", "UK", "GBP"), ("Germany", "Europe", "EUR"), ("United States", "North America", "USD")]
        allocated = [config.customers // 3] * 3
        for i in range(config.customers % 3):
            allocated[i] += 1
        industries = ("Manufacturing", "Energy", "Construction", "Utilities", "Engineering", "Automotive", "Industrial distribution")
        i = 0
        for (country, region, currency), count in zip(regions, allocated):
            raw = [D(str(rng.lognormvariate(0, .8))) for _ in range(count)]
            total = sum(raw)
            target = _d(config.regional_weights[region])
            weights = [(target * x / total).quantize(D(".0000000001")) for x in raw]
            weights[-1] += target - sum(weights)
            for weight in weights:
                i += 1
                customer = _ensure(session, Customer, {"company_id": company.id, "name": f"Fictional Customer {i:03}"}, {"currency_code": currency})
                _ensure(session, CustomerProfile, {"customer_id": customer.id}, {
                    "code": f"CUS-{i:03}", "country": country, "region": region,
                    "industry": industries[(i-1) % len(industries)], "size": ("small", "medium", "large")[i % 3],
                    "risk": ("low", "medium", "high")[i % 3], "credit_limit": D(100000 + (i % 10)*50000),
                    "payment_days": 30 + (i % 3)*15, "preference": list(PRODUCTS)[(i-1) % 5],
                    "demand_weight": weight, "price_sensitivity": D("0.8"), "economic_sensitivity": D("1.0"),
                })
        index = 0
        for name, (factory, margin, names) in PRODUCTS.items():
            division = divisions[name]
            for item in names:
                index += 1
                kind = "service" if item.endswith("service") else "resale" if item == "Replacement seal kit" else "manufactured"
                product = _ensure(session, Product, {"division_id": division.id, "name": item}, {})
                component_materials = [materials[category * 5 + index % 5] for category in BOM_CATEGORIES[name]]
                if kind == "manufactured":
                    material_cost = sum((D(2) * material.purchase_price / D("0.95") for material in component_materials), D(0)).quantize(D(".01"))
                    machine_cost = (D(3) * D("2.1") * D(25) / D(".98")).quantize(D(".01"))
                    labour_cost = (D(3) * D("2.1") * D(20) / D(".98")).quantize(D(".01"))
                    standard_cost = material_cost + machine_cost + labour_cost
                    price = (standard_cost / (1 - margin)).quantize(D(".01"))
                else:
                    price = D(1000 + index * 250)
                    standard_cost = (price * (1-margin)).quantize(D(".01"))
                _ensure(session, ProductProfile, {"product_id": product.id}, {
                    "sku": f"SKU-{index:03}", "description": item, "product_type": kind,
                    "unit": "service" if kind == "service" else "each",
                    "facility_id": factories[factory].id if kind == "manufactured" else None,
                    "selling_price": price, "standard_cost": standard_cost,
                    "target_margin": margin, "lead_days": 30 if kind == "manufactured" else 7,
                    "batch_size": 10 if kind == "manufactured" else 1, "seasonality": "uniform",
                    "regional_exposure": "; ".join(f"{region} {weight:.0%}" for region, weight in config.regional_weights.items()),
                    "demand_sensitivity": D("1.0"), "pricing_sensitivity": D("0.8"),
                    "warranty_months": 12 if kind != "service" else 3, "active": True,
                })
                if kind != "manufactured":
                    continue
                bom = _ensure(session, BomVersion, {"product_id": product.id, "version": "1"},
                              {"effective_from": date(2021, 1, 1), "effective_to": None})
                for material in component_materials:
                    _ensure(session, BomLine, {"bom_id": bom.id, "material_id": material.id},
                            {"quantity": D("2"), "unit": material.unit, "scrap_rate": D("0.05")})
                for number, operation in enumerate(("Machining", "Assembly", "Testing"), 1):
                    _ensure(session, RoutingOperation, {"product_id": product.id, "sequence": number * 10},
                            {"work_centre_id": centres[(factory, operation)].id, "operation": operation,
                             "setup_hours": D("1"), "machine_hours": D("2"), "labour_hours": D("2"),
                             "yield_fraction": D("0.98"), "skill": operation.lower()})
