"""Opening inventory allocation and controlled run-scoped stock movements."""

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from math import prod

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.inventory.models import (
    InventoryBalance,
    InventoryItem,
    InventoryLocation,
    InventoryLocationBalance,
    InventoryMovement,
    InventoryReservation,
    InventoryReservationEvent,
    InventoryRun,
    InventoryWarehouse,
    WipBatch,
)
from enterprisesim.manufacturing.active import resolve
from enterprisesim.manufacturing.design_comparison import compare_designs, product_operations
from enterprisesim.manufacturing.models import (
    BomLine,
    BomVersion,
    FactoryProfile,
    Material,
    ProductProfile,
)
from enterprisesim.manufacturing.standard_cost import StandardCostCalculator
from enterprisesim.models import Account, Company, Facility, Product, ProductDivision
from enterprisesim.money import MoneyType
from enterprisesim.reports import trial_balance
from enterprisesim.seed import OPENING_REFERENCE

OPENING_DATE = date(2021, 1, 1)
OPENING_RUN_KEY = "opening-2021"
RAW_MATERIALS_VALUE = Decimal("4000000.00")
WORK_IN_PROGRESS_VALUE = Decimal("3000000.00")
FINISHED_GOODS_VALUE = Decimal("5000000.00")
OPENING_PROVENANCE = "synthetic 2021 opening allocation"


class InventoryAvailabilityError(ValueError):
    """Reservation request exceeds usable physical stock."""
ZERO = Decimal(0)
CENT = Decimal(".01")
QUANTITY_QUANTUM = Decimal(".000001")
UNIT_COST_QUANTUM = Decimal(".0000000001")

LOCATION_TYPES = (
    ("MAT", "Material storage", "material_storage"),
    ("COMP", "Component storage", "component_storage"),
    ("PROD", "Production staging", "production_staging"),
    ("WIP", "Work in progress", "work_in_progress"),
    ("FG", "Finished goods", "finished_goods"),
    ("QA", "Quality quarantine", "quality_quarantine"),
    ("DSP", "Dispatch staging", "dispatch_staging"),
)


def _money(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("inventory amounts must be finite")
    result = value.quantize(CENT, rounding=ROUND_HALF_UP)
    MoneyType().process_bind_param(result, None)  # Enforce the shared exact GBP range.
    return result


def _quantity(item: InventoryItem, value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError("inventory quantity must be a positive finite Decimal")
    quantum = Decimal(1).scaleb(-item.quantity_scale)
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded != value:
        raise ValueError(f"{item.item_code} quantity must use at most {item.quantity_scale} decimal places")
    return rounded


def _unit_cost(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("unit carrying cost must be a non-negative finite Decimal")
    return value.quantize(UNIT_COST_QUANTUM, rounding=ROUND_HALF_UP)


def _ensure_equal(session: Session, model, keys: dict, values: dict):
    row = session.scalar(select(model).filter_by(**keys))
    if row is None:
        row = model(**keys, **values)
        session.add(row)
        session.flush()
    else:
        for field, value in values.items():
            if getattr(row, field) != value:
                raise ValueError(f"Existing {model.__name__} {keys} differs in {field}")
    return row


def _largest_remainder(total_pence: int, weights: dict[str, Decimal]) -> dict[str, int]:
    positive = {key: value for key, value in weights.items() if value > 0}
    if total_pence < 0 or not positive:
        raise ValueError("opening allocation requires a positive total and at least one positive weight")
    total_weight = sum(positive.values(), ZERO)
    exact = {key: Decimal(total_pence) * weight / total_weight for key, weight in positive.items()}
    result = {key: int(value) for key, value in exact.items()}
    remainder = total_pence - sum(result.values())
    order = sorted(positive, key=lambda key: (-(exact[key] - result[key]), key))
    for key in order[:remainder]:
        result[key] += 1
    return result


def _pounds(pence: int) -> Decimal:
    return Decimal(pence) / Decimal(100)


def _opening_fingerprint(
    revision_version: str,
    revision_digest: str,
    manufacturing_master_digest: str,
    products: list[dict[str, str]],
    materials: list[dict[str, str]],
    bom_rows: list[dict[str, str]],
    mix: dict[str, str],
) -> str:
    payload = {
        "date": OPENING_DATE.isoformat(),
        "version": revision_version,
        "revision_digest": revision_digest,
        "manufacturing_master_digest": manufacturing_master_digest,
        "products": sorted(products, key=lambda row: json.dumps(row, sort_keys=True)),
        "materials": sorted(materials, key=lambda row: json.dumps(row, sort_keys=True)),
        "bom": sorted(bom_rows, key=lambda row: json.dumps(row, sort_keys=True)),
        "reference_mix_units": dict(sorted(mix.items())),
        "method": "BOM-consumption-and-active-reference-mix-v2",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _opening_cost(product_type: str, cost: Decimal) -> Decimal:
    if product_type == "manufactured" or product_type == "resale":
        return _money(cost)
    raise ValueError(f"cannot value physical inventory for product type {product_type}")


def _location_for(
    locations: dict[tuple[int, str], InventoryLocation],
    facility_id: int,
    location_type: str,
) -> InventoryLocation:
    location = locations.get((facility_id, location_type))
    if location is None:
        raise ValueError(f"inventory location missing for facility {facility_id}: {location_type}")
    return location


def _seed_movement(
    session: Session,
    run: InventoryRun,
    item: InventoryItem,
    facility_id: int,
    location: InventoryLocation,
    quantity: Decimal,
    carrying_value: Decimal,
    reference_unit_cost: Decimal,
    idempotency_key: str,
    lot_code: str,
    lot_date: date,
) -> InventoryBalance:
    unit_cost = _unit_cost(reference_unit_cost)
    valuation_adjustment = carrying_value - _money(quantity * unit_cost)
    movement = InventoryMovement(
        run_id=run.id,
        item_id=item.id,
        facility_id=facility_id,
        movement_type="opening",
        effective_date=OPENING_DATE,
        idempotency_key=idempotency_key,
        quantity=quantity,
        quantity_delta=quantity,
        carrying_value=carrying_value,
        value_delta=carrying_value,
        valuation_adjustment_gbp=valuation_adjustment,
        unit_carrying_cost=unit_cost,
        from_location_id=None,
        to_location_id=location.id,
        lot_code=lot_code,
        lot_date=lot_date,
        reason="Opening subledger allocation",
        provenance=OPENING_PROVENANCE,
    )
    session.add(movement)
    session.flush()
    balance = session.scalar(
        select(InventoryBalance).where(
            InventoryBalance.run_id == run.id,
            InventoryBalance.item_id == item.id,
            InventoryBalance.facility_id == facility_id,
        )
    )
    if balance is None:
        balance = InventoryBalance(
            run_id=run.id, item_id=item.id, facility_id=facility_id,
            quantity=ZERO, carrying_value=ZERO,
        )
        session.add(balance)
        session.flush()
    balance.quantity += quantity
    balance.carrying_value += carrying_value
    location_balance = session.scalar(
        select(InventoryLocationBalance).where(
            InventoryLocationBalance.balance_id == balance.id,
            InventoryLocationBalance.location_id == location.id,
        )
    )
    if location_balance is None:
        location_balance = InventoryLocationBalance(
            balance_id=balance.id, location_id=location.id, quantity=ZERO,
        )
        session.add(location_balance)
    location_balance.quantity += quantity
    return balance


def seed_opening_inventory(session: Session, company_name: str) -> dict[str, object]:
    """Create an idempotent 2021 opening subledger without posting journals."""
    from enterprisesim.inventory.reports import reconcile_opening_inventory

    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        controls = {row.code: row for row in trial_balance(
            session, company.id, as_of=OPENING_DATE, reference=OPENING_REFERENCE)}
        expected_controls = {"1200": RAW_MATERIALS_VALUE,
                             "1210": WORK_IN_PROGRESS_VALUE,
                             "1220": FINISHED_GOODS_VALUE}
        for code, expected in expected_controls.items():
            row = controls.get(code)
            balance = ZERO if row is None else row.debit - row.credit
            if balance != expected:
                raise ValueError(f"opening inventory control account {code} must equal GBP {expected}")
        accounts = {
            account.code: account
            for account in session.scalars(select(Account).where(
                Account.company_id == company.id, Account.code.in_(expected_controls)))
        }
        if set(accounts) != set(expected_controls):
            raise ValueError("opening inventory control accounts are incomplete")
        factory_rows = session.execute(
            select(Facility, FactoryProfile)
            .join(FactoryProfile, FactoryProfile.facility_id == Facility.id)
            .where(Facility.company_id == company.id)
            .order_by(FactoryProfile.code)
        ).all()
        if len(factory_rows) != 2:
            raise ValueError("opening inventory allocation requires the two configured manufacturing facilities")
        factory_by_facility = {facility.id: profile for facility, profile in factory_rows}
        warehouse_by_facility: dict[int, InventoryWarehouse] = {}
        location_by_facility_type: dict[tuple[int, str], InventoryLocation] = {}
        for facility, factory in factory_rows:
            warehouse = _ensure_equal(
                session, InventoryWarehouse,
                {"company_id": company.id, "code": f"WH-{factory.code}"},
                {"facility_id": facility.id, "name": f"{factory.location} logical warehouse"},
            )
            warehouse_by_facility[facility.id] = warehouse
            for suffix, name, location_type in LOCATION_TYPES:
                location = _ensure_equal(
                    session, InventoryLocation,
                    {"warehouse_id": warehouse.id, "code": f"{factory.code}-{suffix}"},
                    {"name": name, "location_type": location_type},
                )
                location_by_facility_type[(facility.id, location_type)] = location

        revision, active = resolve(session, company_name)
        calculator = StandardCostCalculator(session, company_name)
        feasibility = compare_designs(session, company_name, active.design_config)
        mix_values = feasibility["designs"][active.design_name]["product_mix_units"]
        product_rows = session.execute(
            select(Product, ProductProfile)
            .join(ProductProfile, ProductProfile.product_id == Product.id)
            .join(ProductDivision, ProductDivision.id == Product.division_id)
            .where(
                ProductDivision.company_id == company.id,
                ProductProfile.active.is_(True),
            )
            .order_by(ProductProfile.sku)
        ).all()
        product_fingerprint: list[dict[str, str]] = []
        sku_to_product: dict[str, tuple[Product, ProductProfile]] = {}
        product_weights: dict[str, Decimal] = {}
        product_costs: dict[str, Decimal] = {}
        product_units: dict[str, Decimal] = {}
        for product, profile in product_rows:
            sku_to_product[profile.sku] = (product, profile)
            mix = Decimal(str(mix_values.get(profile.sku, 0)))
            if profile.product_type == "manufactured":
                cost_detail = calculator.calculate(profile.sku)
                unit_cost = _opening_cost(profile.product_type, cost_detail["inventory_standard_cost_gbp"])
                route = product_operations(
                    session, active.design_config, active.design_name,
                    product, profile,
                    session.get(ProductDivision, product.division_id),
                )
                yield_fraction = Decimal(str(prod(operation.yield_fraction for operation in route)))
                bom = session.scalar(select(BomVersion).where(BomVersion.product_id == product.id))
                if bom is None or yield_fraction <= 0:
                    raise ValueError(f"active BOM or routing is missing for {profile.sku}")
                lines = session.execute(
                    select(BomLine, Material).join(Material, Material.id == BomLine.material_id)
                    .where(BomLine.bom_id == bom.id).order_by(Material.code)
                ).all()
                if not lines:
                    raise ValueError(f"active BOM is empty for {profile.sku}")
                for line, material in lines:
                    if line.unit != material.unit or material.currency_code != company.reporting_currency:
                        raise ValueError(f"BOM unit or currency mismatch for {profile.sku}/{material.code}")
                    if line.quantity <= 0:
                        raise ValueError(f"invalid BOM quantity for {profile.sku}/{material.code}")
                product_weights[profile.sku] = mix * unit_cost
                product_costs[profile.sku] = unit_cost
                product_units[profile.sku] = mix
            elif profile.product_type == "resale":
                unit_cost = _opening_cost(profile.product_type, profile.standard_cost)
                product_weights[profile.sku] = mix * unit_cost
                product_costs[profile.sku] = unit_cost
                product_units[profile.sku] = mix
            elif profile.product_type == "service":
                if profile.unit != "service":
                    raise ValueError(f"service product has unexpected stock unit: {profile.sku}")
            else:
                raise ValueError(f"unsupported product type {profile.product_type}: {profile.sku}")
            product_fingerprint.append({
                "sku": profile.sku,
                "type": profile.product_type,
                "unit": profile.unit,
                "facility_id": "" if profile.facility_id is None else str(profile.facility_id),
                "cost": str(profile.standard_cost),
                "active": str(profile.active),
            })

        materials = session.scalars(select(Material).order_by(Material.code)).all()
        material_usage: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
        material_fingerprint: list[dict[str, str]] = []
        bom_fingerprint: list[dict[str, str]] = []
        for material in materials:
            category = "raw_materials" if material.category in {"Steel", "Aluminium", "Castings"} else "purchased_components"
            material_fingerprint.append({
                "code": material.code, "category": material.category, "unit": material.unit,
                "price": str(material.purchase_price), "currency": material.currency_code,
            })
            item_code = f"MAT:{material.code}"
            _ensure_equal(
                session, InventoryItem,
                {"company_id": company.id, "item_code": item_code},
                {
                    "source_type": "material", "material_id": material.id, "product_id": None,
                    "category": category, "unit": material.unit,
                    "countable": material.unit == "each",
                    "quantity_scale": 0 if material.unit == "each" else 6,
                    "control_account_id": accounts["1200"].id,
                },
            )
        for product, profile in product_rows:
            categories = (
                [("finished_goods", accounts["1220"].id), ("work_in_progress", accounts["1210"].id)]
                if profile.product_type == "manufactured"
                else [("resale_inventory", accounts["1220"].id)]
                if profile.product_type == "resale"
                else []
            )
            for category, account_id in categories:
                suffix = "WIP" if category == "work_in_progress" else "FG"
                _ensure_equal(
                    session, InventoryItem,
                    {"company_id": company.id, "item_code": f"SKU:{profile.sku}:{suffix}"},
                    {
                        "source_type": "product", "material_id": None, "product_id": product.id,
                        "category": category, "unit": profile.unit,
                        "countable": profile.unit == "each",
                        "quantity_scale": 0 if profile.unit == "each" else 6,
                        "control_account_id": account_id,
                    },
                )

        # Use the active BOM, route yield and reference manufacturing mix to
        # identify differentiated material requirements at each facility.
        for product, profile in product_rows:
            if profile.product_type != "manufactured":
                continue
            mix = product_units.get(profile.sku, ZERO)
            if mix <= 0:
                continue
            division = session.get(
                ProductDivision,
                product.division_id,
            )
            route = product_operations(
                session, active.design_config, active.design_name, product, profile, division)
            yield_fraction = Decimal(str(prod(operation.yield_fraction for operation in route)))
            bom = session.scalar(select(BomVersion).where(BomVersion.product_id == product.id))
            for line, material in session.execute(
                select(BomLine, Material).join(Material, Material.id == BomLine.material_id)
                .where(BomLine.bom_id == bom.id).order_by(Material.code)
            ):
                quantity = line.quantity * mix / (1 - line.scrap_rate) / yield_fraction
                material_usage[(material.id, profile.facility_id)] += quantity
                bom_fingerprint.append({
                    "sku": profile.sku, "material": material.code,
                    "quantity": str(line.quantity), "unit": line.unit,
                    "scrap": str(line.scrap_rate), "mix": str(mix),
                    "yield": str(yield_fraction),
                })

        fingerprint = _opening_fingerprint(
            revision.version, revision.digest, revision.master_digest,
            product_fingerprint, material_fingerprint,
            bom_fingerprint, {sku: str(value) for sku, value in sorted(product_units.items())},
        )
        run = session.scalar(select(InventoryRun).where(
            InventoryRun.company_id == company.id,
            InventoryRun.run_key == OPENING_RUN_KEY,
        ))
        if run is not None:
            if run.run_type != "opening" or run.start_date != OPENING_DATE or run.source_fingerprint != fingerprint:
                raise ValueError("existing opening inventory differs from the active manufacturing inputs")
            existing_result = reconcile_opening_inventory(session, company_name)
            if not existing_result["reconciled"]:
                raise ValueError("existing opening inventory no longer reconciles to the opening ledger")
            return existing_result

        for material in materials:
            for facility_id in factory_by_facility:
                usage = material_usage.get((material.id, facility_id), ZERO)
                if usage > 0:
                    material_usage[(material.id, facility_id)] = usage * material.purchase_price
        material_weights = {
            f"{material_id}:{facility_id}": weight
            for (material_id, facility_id), weight in material_usage.items()
            if weight > 0
        }
        material_pence = _largest_remainder(
            int(RAW_MATERIALS_VALUE * 100), material_weights)
        if not material_pence:
            raise ValueError("active BOM and reference demand provide no opening material allocation")

        finished_weights: dict[str, Decimal] = {}
        finished_facility_shares: dict[str, dict[int, Decimal]] = {}
        for sku, weight in product_weights.items():
            if weight <= 0:
                continue
            product, profile = sku_to_product[sku]
            if profile.product_type == "manufactured":
                finished_weights[sku] = weight
                finished_facility_shares[sku] = {profile.facility_id: Decimal(1)}
            else:
                finished_weights[sku] = weight
                total_employees = sum(factory.employees for factory in factory_by_facility.values())
                finished_facility_shares[sku] = {
                    facility_id: Decimal(factory.employees) / Decimal(total_employees)
                    for facility_id, factory in factory_by_facility.items()
                }
        finished_pence = _largest_remainder(int(FINISHED_GOODS_VALUE * 100), finished_weights)

        wip_weights = {
            sku: product_units[sku] * product_costs[sku]
            for sku, (_, profile) in sku_to_product.items()
            if profile.product_type == "manufactured" and product_units.get(sku, ZERO) > 0
        }
        wip_pence = _largest_remainder(int(WORK_IN_PROGRESS_VALUE * 100), wip_weights)

        run = InventoryRun(
            company_id=company.id, run_key=OPENING_RUN_KEY, run_type="opening",
            start_date=OPENING_DATE, end_date=OPENING_DATE,
            source_fingerprint=fingerprint,
        )
        session.add(run)
        session.flush()
        items = {
            item.item_code: item
            for item in session.scalars(select(InventoryItem).where(InventoryItem.company_id == company.id))
        }

        for key, pence in sorted(material_pence.items()):
            material_id_str, facility_id_str = key.split(":")
            material_id, facility_id = int(material_id_str), int(facility_id_str)
            material = session.get(Material, material_id)
            item = items[f"MAT:{material.code}"]
            value = _pounds(pence)
            source_unit_cost = material.purchase_price
            quantum = Decimal(1).scaleb(-item.quantity_scale)
            quantity = (value / source_unit_cost).quantize(quantum, rounding=ROUND_HALF_UP)
            if quantity <= 0:
                raise ValueError(f"opening value is too small to create a quantity for {item.item_code}")
            lot_day = date(2020, 1, 1).fromordinal(
                date(2020, 1, 1).toordinal() + int(material.code.split("-")[-1]) % 365)
            _seed_movement(
                session, run, item, facility_id,
                _location_for(
                    location_by_facility_type, facility_id,
                    "material_storage" if item.category == "raw_materials" else "component_storage",
                ),
                quantity, value, source_unit_cost,
                f"OPENING-MAT-{material.code}-{factory_by_facility[facility_id].code}",
                f"SYN-RM-{material.code}-{factory_by_facility[facility_id].code}", lot_day,
            )

        for sku, pence in sorted(finished_pence.items()):
            product, profile = sku_to_product[sku]
            value = _pounds(pence)
            shares = finished_facility_shares[sku]
            facility_pence = _largest_remainder(pence, {
                str(facility_id): share for facility_id, share in shares.items()
            })
            item = items[f"SKU:{sku}:FG"]
            for facility_key, amount_pence in sorted(facility_pence.items()):
                facility_id = int(facility_key)
                line_value = _pounds(amount_pence)
                unit_cost = product_costs[sku]
                quantity = max(
                    1,
                    int((line_value / unit_cost).quantize(Decimal(1), rounding=ROUND_HALF_UP)),
                )
                lot_day = date(2020, 6, 1).fromordinal(
                    date(2020, 6, 1).toordinal() + int(sku.split("-")[-1]) % 180)
                _seed_movement(
                    session, run, item, facility_id,
                    _location_for(location_by_facility_type, facility_id, "finished_goods"),
                    Decimal(quantity), line_value, unit_cost,
                    f"OPENING-FG-{sku}-{factory_by_facility[facility_id].code}",
                    f"SYN-FG-{sku}-{factory_by_facility[facility_id].code}", lot_day,
                )

        for sku, pence in sorted(wip_pence.items()):
            product, profile = sku_to_product[sku]
            facility_id = profile.facility_id
            item = items[f"SKU:{sku}:WIP"]
            value = _pounds(pence)
            unit_cost = product_costs[sku]
            quantity = max(
                1,
                int((value / unit_cost).quantize(Decimal(1), rounding=ROUND_HALF_UP)),
            )
            batch_code = f"SYN-WIP-{sku}-2021-OPEN"
            production_date = date(2020, 10, 1).fromordinal(
                date(2020, 10, 1).toordinal() + int(sku.split("-")[-1]) % 90)
            batch = WipBatch(
                run_id=run.id, item_id=item.id, product_id=product.id, facility_id=facility_id,
                batch_code=batch_code, planned_quantity=Decimal(quantity),
                current_stage="legacy_stage_unrecorded",
                material_cost=ZERO, labour_cost=ZERO, other_conversion_cost=ZERO,
                unallocated_legacy_cost=value, carrying_value=value,
                production_date=production_date, provenance=OPENING_PROVENANCE,
                configuration_fingerprint=fingerprint,
            )
            session.add(batch)
            _seed_movement(
                session, run, item, facility_id,
                _location_for(location_by_facility_type, facility_id, "work_in_progress"),
                Decimal(quantity), value, unit_cost, f"OPENING-WIP-{sku}",
                batch_code, production_date,
            )
        session.flush()
        result = reconcile_opening_inventory(session, company_name)
        if not result["reconciled"]:
            raise ValueError("opening inventory subledger does not reconcile to the opening ledger")
        return result


def create_inventory_run(
    session: Session,
    company_name: str,
    run_key: str,
    start_date: date,
    run_type: str = "demonstration",
    end_date: date | None = None,
) -> int:
    if run_type not in {"operational", "demonstration"}:
        raise ValueError("new inventory runs must be operational or demonstration runs")
    if not run_key or start_date == OPENING_DATE:
        raise ValueError("inventory run key and a non-opening start date are required")
    if end_date is not None and end_date < start_date:
        raise ValueError("inventory run end date precedes its start date")
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        existing = session.scalar(select(InventoryRun).where(
            InventoryRun.company_id == company.id, InventoryRun.run_key == run_key))
        if existing is not None:
            if (existing.run_type, existing.start_date, existing.end_date) != (run_type, start_date, end_date):
                raise ValueError("inventory run key already exists with different settings")
            return existing.id
        run = InventoryRun(
            company_id=company.id, run_key=run_key, run_type=run_type,
            start_date=start_date, end_date=end_date, source_fingerprint=None,
        )
        session.add(run)
        session.flush()
        return run.id


def _get_context(session: Session, run_key: str, item_code: str, facility_id: int, effective_date: date):
    run = session.scalar(select(InventoryRun).where(InventoryRun.run_key == run_key))
    if run is None:
        raise ValueError(f"inventory run not found: {run_key}")
    if run.run_type == "opening":
        raise ValueError("the canonical opening inventory run is immutable")
    if effective_date < run.start_date or (run.end_date is not None and effective_date > run.end_date):
        raise ValueError("movement date is outside the inventory run")
    item = session.scalar(select(InventoryItem).where(
        InventoryItem.company_id == run.company_id, InventoryItem.item_code == item_code))
    if item is None:
        raise ValueError(f"inventory item not found: {item_code}")
    facility = session.get(Facility, facility_id)
    if facility is None or facility.company_id != run.company_id:
        raise ValueError("inventory facility does not belong to the run company")
    return run, item


def _check_chronology(session: Session, run: InventoryRun, effective_date: date) -> None:
    latest_movement = session.scalar(select(InventoryMovement.effective_date).where(
        InventoryMovement.run_id == run.id).order_by(InventoryMovement.effective_date.desc()).limit(1))
    latest_reservation = session.scalar(select(InventoryReservationEvent.effective_date).where(
        InventoryReservationEvent.run_id == run.id)
        .order_by(InventoryReservationEvent.effective_date.desc()).limit(1))
    latest = max((value for value in (latest_movement, latest_reservation) if value is not None), default=None)
    if latest is not None and effective_date < latest:
        raise ValueError("inventory events must be recorded in chronological order")


def _get_location(session: Session, run: InventoryRun, facility_id: int, location_code: str) -> InventoryLocation:
    location = session.scalar(
        select(InventoryLocation)
        .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
        .where(
            InventoryLocation.code == location_code,
            InventoryWarehouse.company_id == run.company_id,
            InventoryWarehouse.facility_id == facility_id,
        )
    )
    if location is None:
        raise ValueError(f"inventory location not found at facility: {location_code}")
    return location


def _pool_and_location(
    session: Session,
    run: InventoryRun,
    item: InventoryItem,
    facility_id: int,
    location: InventoryLocation,
) -> tuple[InventoryBalance, InventoryLocationBalance]:
    pool = session.scalar(select(InventoryBalance).where(
        InventoryBalance.run_id == run.id,
        InventoryBalance.item_id == item.id,
        InventoryBalance.facility_id == facility_id,
    ))
    if pool is None:
        pool = InventoryBalance(
            run_id=run.id, item_id=item.id, facility_id=facility_id,
            quantity=ZERO, carrying_value=ZERO,
        )
        session.add(pool)
        session.flush()
    location_balance = session.scalar(select(InventoryLocationBalance).where(
        InventoryLocationBalance.balance_id == pool.id,
        InventoryLocationBalance.location_id == location.id,
    ))
    if location_balance is None:
        location_balance = InventoryLocationBalance(balance_id=pool.id, location_id=location.id, quantity=ZERO)
        session.add(location_balance)
        session.flush()
    location_total = session.scalar(select(
        func.coalesce(func.sum(InventoryLocationBalance.quantity), 0)
    ).where(InventoryLocationBalance.balance_id == pool.id))
    if Decimal(str(location_total)) != pool.quantity:
        raise ValueError("inventory location quantities do not reconcile to the facility pool")
    return pool, location_balance


def _active_reservations(
    session: Session,
    run_id: int,
    item_id: int,
    facility_id: int,
    location_id: int,
    as_of: date,
) -> Decimal:
    rows = session.execute(
        select(InventoryReservationEvent, InventoryReservation)
        .join(InventoryReservation, InventoryReservation.id == InventoryReservationEvent.reservation_id)
        .where(
            InventoryReservationEvent.run_id == run_id,
            InventoryReservationEvent.effective_date <= as_of,
            InventoryReservation.item_id == item_id,
            InventoryReservation.facility_id == facility_id,
            InventoryReservation.location_id == location_id,
        )
    ).all()
    return sum(
        (event.quantity if event.action == "reserve" else -event.quantity for event, _ in rows),
        ZERO,
    )


def _available(
    session: Session,
    run: InventoryRun,
    item: InventoryItem,
    facility_id: int,
    location: InventoryLocation,
    location_balance: InventoryLocationBalance,
    as_of: date,
) -> Decimal:
    if location.location_type == "quality_quarantine":
        return ZERO
    reserved = _active_reservations(session, run.id, item.id, facility_id, location.id, as_of)
    available = location_balance.quantity - reserved
    if available < 0:
        raise ValueError("active inventory reservations exceed physical stock")
    return available


def _existing_movement(
    session: Session,
    run: InventoryRun,
    idempotency_key: str,
    expected: dict[str, object],
) -> InventoryMovement | None:
    movement = session.scalar(select(InventoryMovement).where(
        InventoryMovement.run_id == run.id,
        InventoryMovement.idempotency_key == idempotency_key,
    ))
    if movement is None:
        return None
    for field, value in expected.items():
        if getattr(movement, field) != value:
            raise ValueError("movement idempotency key was reused with different input")
    return movement


def _write_movement(
    session: Session,
    run: InventoryRun,
    item: InventoryItem,
    facility_id: int,
    movement_type: str,
    effective_date: date,
    idempotency_key: str,
    quantity: Decimal,
    quantity_delta: Decimal,
    carrying_value: Decimal,
    value_delta: Decimal,
    unit_carrying_cost: Decimal,
    from_location: InventoryLocation | None,
    to_location: InventoryLocation | None,
    reason: str,
) -> InventoryMovement:
    movement = InventoryMovement(
        run_id=run.id, item_id=item.id, facility_id=facility_id,
        movement_type=movement_type, effective_date=effective_date,
        idempotency_key=idempotency_key, quantity=quantity,
        quantity_delta=quantity_delta, carrying_value=carrying_value,
        value_delta=value_delta, unit_carrying_cost=unit_carrying_cost,
        from_location_id=None if from_location is None else from_location.id,
        to_location_id=None if to_location is None else to_location.id,
        lot_code=None, lot_date=None, reason=reason,
        provenance="controlled inventory movement service",
    )
    session.add(movement)
    if from_location is not None or to_location is not None:
        pool, _ = _pool_and_location(session, run, item, facility_id,
                                     from_location or to_location)
        if from_location is not None:
            source_balance = session.scalar(select(InventoryLocationBalance).where(
                InventoryLocationBalance.balance_id == pool.id,
                InventoryLocationBalance.location_id == from_location.id,
            ))
            if source_balance is None or source_balance.quantity < quantity:
                raise ValueError("inventory movement would create negative physical stock")
            source_balance.quantity -= quantity
        if to_location is not None:
            destination_balance = session.scalar(select(InventoryLocationBalance).where(
                InventoryLocationBalance.balance_id == pool.id,
                InventoryLocationBalance.location_id == to_location.id,
            ))
            if destination_balance is None:
                destination_balance = InventoryLocationBalance(
                    balance_id=pool.id, location_id=to_location.id, quantity=ZERO)
                session.add(destination_balance)
            destination_balance.quantity += quantity
        pool.quantity += quantity_delta
        pool.carrying_value += value_delta
        if pool.quantity < 0 or pool.carrying_value < 0:
            raise ValueError("inventory movement would create a negative pool")
        if pool.quantity == 0 and pool.carrying_value != 0:
            raise ValueError("zero inventory quantity must have zero carrying value")
    session.flush()
    return movement


def receive_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, quantity: Decimal, unit_cost_gbp: Decimal,
    effective_date: date, idempotency_key: str, reason: str,
) -> int:
    with session.begin():
        return receive_inventory_in_transaction(
            session, run_key, item_code, facility_id, location_code, quantity, unit_cost_gbp,
            effective_date, idempotency_key, reason,
        )


def receive_inventory_in_transaction(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, quantity: Decimal, unit_cost_gbp: Decimal,
    effective_date: date, idempotency_key: str, reason: str,
    carrying_value_gbp: Decimal | None = None,
) -> int:
    """Post a receipt into an existing caller-owned transaction."""
    if not session.in_transaction():
        raise ValueError("transactional inventory receipt requires an active transaction")
    run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
    quantity = _quantity(item, quantity)
    unit_cost = _unit_cost(unit_cost_gbp)
    if (unit_cost <= 0 and carrying_value_gbp is None) or not reason or not idempotency_key:
        raise ValueError("receipt requires positive unit cost, idempotency key and reason")
    if carrying_value_gbp is not None:
        if not isinstance(carrying_value_gbp, Decimal) or not carrying_value_gbp.is_finite() \
                or carrying_value_gbp < 0:
            raise ValueError("explicit receipt carrying value must be a non-negative finite Decimal")
        amount = _money(carrying_value_gbp)
        unit_cost = _unit_cost(amount / quantity)
    else:
        amount = _money(quantity * unit_cost)
    location = _get_location(session, run, facility_id, location_code)
    expected = {
        "item_id": item.id, "facility_id": facility_id, "movement_type": "receipt",
        "effective_date": effective_date, "quantity": quantity, "carrying_value": amount,
        "from_location_id": None, "to_location_id": location.id, "reason": reason,
    }
    existing = _existing_movement(session, run, idempotency_key, expected)
    if existing is not None:
        return existing.id
    _check_chronology(session, run, effective_date)
    return _write_movement(
        session, run, item, facility_id, "receipt", effective_date, idempotency_key,
        quantity, quantity, amount, amount, unit_cost, None, location, reason,
    ).id


def issue_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, quantity: Decimal, effective_date: date,
    idempotency_key: str, reason: str,
) -> int:
    with session.begin():
        run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
        quantity = _quantity(item, quantity)
        location = _get_location(session, run, facility_id, location_code)
        expected = {
            "item_id": item.id, "facility_id": facility_id, "movement_type": "issue",
            "effective_date": effective_date, "quantity": quantity,
            "from_location_id": location.id, "to_location_id": None, "reason": reason,
        }
        existing = _existing_movement(session, run, idempotency_key, expected)
        if existing is not None:
            return existing.id
        _check_chronology(session, run, effective_date)
        pool, location_balance = _pool_and_location(session, run, item, facility_id, location)
        if quantity > _available(session, run, item, facility_id, location, location_balance, effective_date):
            raise ValueError("issue exceeds available non-quarantined inventory")
        if quantity > pool.quantity:
            raise ValueError("issue exceeds physical inventory")
        amount = pool.carrying_value if quantity == pool.quantity else _money(
            pool.carrying_value * quantity / pool.quantity)
        unit_cost = _unit_cost(amount / quantity)
        return _write_movement(
            session, run, item, facility_id, "issue", effective_date, idempotency_key,
            quantity, -quantity, amount, -amount, unit_cost, location, None, reason,
        ).id


def issue_reserved_inventory_in_transaction(
    session: Session,
    run_key: str,
    item_code: str,
    facility_id: int,
    reservation_key: str,
    quantity: Decimal,
    effective_date: date,
    idempotency_key: str,
    reason: str,
) -> tuple[int, int]:
    """Issue reserved stock and release that reservation in the caller's transaction."""
    if not session.in_transaction():
        raise RuntimeError("reserved inventory issue requires an active transaction")
    if not idempotency_key or not reason:
        raise ValueError("reserved inventory issue requires an idempotency key and reason")
    run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
    quantity = _quantity(item, quantity)
    reservation = session.scalar(select(InventoryReservation).where(
        InventoryReservation.run_id == run.id,
        InventoryReservation.reservation_key == reservation_key,
    ).with_for_update().execution_options(populate_existing=True))
    if reservation is None:
        raise ValueError(f"inventory reservation not found: {reservation_key}")
    if reservation.item_id != item.id or reservation.facility_id != facility_id:
        raise ValueError("inventory reservation does not match the issue item and facility")
    location = session.get(InventoryLocation, reservation.location_id)
    if location is None:
        raise ValueError("inventory reservation location is missing")

    expected = {
        "item_id": item.id,
        "facility_id": facility_id,
        "movement_type": "issue",
        "effective_date": effective_date,
        "quantity": quantity,
        "from_location_id": location.id,
        "to_location_id": None,
        "reason": reason,
    }
    existing = _existing_movement(session, run, idempotency_key, expected)
    reservation_release_key = f"MFG-ISSUE-REL:{idempotency_key}"
    if existing is not None:
        released = session.scalar(select(InventoryReservationEvent).where(
            InventoryReservationEvent.run_id == run.id,
            InventoryReservationEvent.idempotency_key == reservation_release_key,
        ))
        if (
            released is None or released.reservation_id != reservation.id
            or released.action != "release" or released.quantity != quantity
            or released.effective_date != effective_date
        ):
            raise ValueError("existing reserved issue has no matching reservation release")
        return existing.id, reservation.id

    _check_chronology(session, run, effective_date)
    reservation_events = session.scalars(select(InventoryReservationEvent).where(
        InventoryReservationEvent.reservation_id == reservation.id,
        InventoryReservationEvent.effective_date <= effective_date,
    ).order_by(
        InventoryReservationEvent.effective_date,
        InventoryReservationEvent.id,
    )).all()
    active_reserved = sum(
        (
            event.quantity if event.action == "reserve" else -event.quantity
            for event in reservation_events
        ),
        ZERO,
    )
    if quantity > active_reserved:
        raise ValueError("reserved issue exceeds the active reservation quantity")
    pool, location_balance = _pool_and_location(
        session, run, item, facility_id, location,
    )
    locked_pool = session.scalar(
        select(InventoryBalance).where(
            InventoryBalance.id == pool.id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if locked_pool is None:
        raise ValueError("inventory balance disappeared during reserved issue")
    if quantity > location_balance.quantity or quantity > locked_pool.quantity:
        raise ValueError("reserved issue exceeds physical inventory")
    amount = locked_pool.carrying_value if quantity == locked_pool.quantity else _money(
        locked_pool.carrying_value * quantity / locked_pool.quantity,
    )
    unit_cost = _unit_cost(amount / quantity)
    movement = _write_movement(
        session, run, item, facility_id, "issue", effective_date, idempotency_key,
        quantity, -quantity, amount, -amount, unit_cost, location, None, reason,
    )
    release_inventory_reservation_in_transaction(
        session, run.run_key, reservation.reservation_key, quantity,
        effective_date, reservation_release_key, reason,
    )
    return movement.id, reservation.id


def transfer_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    from_location_code: str, to_location_code: str, quantity: Decimal,
    effective_date: date, idempotency_key: str, reason: str,
) -> int:
    with session.begin():
        run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
        quantity = _quantity(item, quantity)
        source = _get_location(session, run, facility_id, from_location_code)
        destination = _get_location(session, run, facility_id, to_location_code)
        if source.id == destination.id:
            raise ValueError("transfer source and destination must differ")
        expected = {
            "item_id": item.id, "facility_id": facility_id, "movement_type": "transfer",
            "effective_date": effective_date, "quantity": quantity,
            "from_location_id": source.id, "to_location_id": destination.id, "reason": reason,
        }
        existing = _existing_movement(session, run, idempotency_key, expected)
        if existing is not None:
            return existing.id
        _check_chronology(session, run, effective_date)
        pool, source_balance = _pool_and_location(session, run, item, facility_id, source)
        if quantity > _available(session, run, item, facility_id, source, source_balance, effective_date):
            raise ValueError("transfer exceeds available non-quarantined inventory")
        amount = _money(pool.carrying_value * quantity / pool.quantity)
        unit_cost = _unit_cost(amount / quantity)
        return _write_movement(
            session, run, item, facility_id, "transfer", effective_date, idempotency_key,
            quantity, ZERO, amount, ZERO, unit_cost, source, destination, reason,
        ).id


def adjust_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, quantity_delta: Decimal, effective_date: date,
    idempotency_key: str, reason: str, unit_cost_gbp: Decimal | None = None,
) -> int:
    if not isinstance(quantity_delta, Decimal) or not quantity_delta.is_finite() or quantity_delta == 0:
        raise ValueError("adjustment quantity must be a non-zero finite Decimal")
    with session.begin():
        run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
        quantity = _quantity(item, abs(quantity_delta))
        location = _get_location(session, run, facility_id, location_code)
        source = location if quantity_delta < 0 else None
        destination = location if quantity_delta > 0 else None
        expected = {
            "item_id": item.id, "facility_id": facility_id, "movement_type": "adjustment",
            "effective_date": effective_date, "quantity": quantity,
            "from_location_id": None if source is None else source.id,
            "to_location_id": None if destination is None else destination.id, "reason": reason,
        }
        existing = _existing_movement(session, run, idempotency_key, expected)
        if existing is not None:
            return existing.id
        _check_chronology(session, run, effective_date)
        pool, location_balance = _pool_and_location(session, run, item, facility_id, location)
        if quantity_delta > 0:
            if unit_cost_gbp is None:
                raise ValueError("positive adjustments require a GBP unit cost")
            unit_cost = _unit_cost(unit_cost_gbp)
            if unit_cost <= 0:
                raise ValueError("positive adjustments require a positive GBP unit cost")
            amount = _money(quantity * unit_cost)
            delta = quantity
            value_delta = amount
            source, destination = None, location
        else:
            if quantity > _available(session, run, item, facility_id, location, location_balance, effective_date):
                raise ValueError("negative adjustment exceeds available non-quarantined inventory")
            if quantity > pool.quantity:
                raise ValueError("negative adjustment exceeds physical inventory")
            amount = pool.carrying_value if quantity == pool.quantity else _money(
                pool.carrying_value * quantity / pool.quantity)
            unit_cost = _unit_cost(amount / quantity)
            delta = -quantity
            value_delta = -amount
            source, destination = location, None
        return _write_movement(
            session, run, item, facility_id, "adjustment", effective_date, idempotency_key,
            quantity, delta, amount, value_delta, unit_cost, source, destination, reason,
        ).id


def _move_to_quarantine(
    session: Session, run_key: str, item_code: str, facility_id: int,
    source_code: str, destination_code: str, quantity: Decimal, effective_date: date,
    idempotency_key: str, reason: str,     movement_type: str,
) -> int:
    with session.begin():
        run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
        quantity = _quantity(item, quantity)
        source = _get_location(session, run, facility_id, source_code)
        destination = _get_location(session, run, facility_id, destination_code)
        if movement_type == "quarantine" and destination.location_type != "quality_quarantine":
            raise ValueError("quarantine destination must be a quality quarantine location")
        if movement_type == "release" and source.location_type != "quality_quarantine":
            raise ValueError("release source must be a quality quarantine location")
        if source.id == destination.id:
            raise ValueError("quarantine and release locations must differ")
        expected = {
            "item_id": item.id, "facility_id": facility_id, "movement_type": movement_type,
            "effective_date": effective_date, "quantity": quantity,
            "from_location_id": source.id, "to_location_id": destination.id, "reason": reason,
        }
        existing = _existing_movement(session, run, idempotency_key, expected)
        if existing is not None:
            return existing.id
        _check_chronology(session, run, effective_date)
        pool, source_balance = _pool_and_location(session, run, item, facility_id, source)
        if quantity > source_balance.quantity:
            raise ValueError("quarantine movement exceeds physical stock")
        if movement_type == "quarantine" and quantity > _available(
            session, run, item, facility_id, source, source_balance, effective_date
        ):
            raise ValueError("cannot quarantine reserved inventory")
        amount = _money(pool.carrying_value * quantity / pool.quantity)
        unit_cost = _unit_cost(amount / quantity)
        return _write_movement(
            session, run, item, facility_id, movement_type, effective_date, idempotency_key,
            quantity, ZERO, amount, ZERO, unit_cost, source, destination, reason,
        ).id


def quarantine_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    source_code: str, quarantine_code: str, quantity: Decimal, effective_date: date,
    idempotency_key: str, reason: str,
) -> int:
    return _move_to_quarantine(
        session, run_key, item_code, facility_id, source_code, quarantine_code,
        quantity, effective_date, idempotency_key, reason, "quarantine",
    )


def release_quarantined_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    quarantine_code: str, destination_code: str, quantity: Decimal, effective_date: date,
    idempotency_key: str, reason: str,
) -> int:
    return _move_to_quarantine(
        session, run_key, item_code, facility_id, quarantine_code, destination_code,
        quantity, effective_date, idempotency_key, reason, "release",
    )


def reserve_inventory(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, reservation_key: str, source_reference: str,
    quantity: Decimal, effective_date: date, reason: str,
) -> int:
    with session.begin():
        return reserve_inventory_in_transaction(
            session, run_key, item_code, facility_id, location_code, reservation_key,
            source_reference, quantity, effective_date, reason,
        )


def reserve_inventory_in_transaction(
    session: Session, run_key: str, item_code: str, facility_id: int,
    location_code: str, reservation_key: str, source_reference: str,
    quantity: Decimal, effective_date: date, reason: str,
) -> int:
    """Create one reservation inside a caller-owned transaction."""
    if not session.in_transaction():
        raise RuntimeError("reservation transaction is not active")
    run, item = _get_context(session, run_key, item_code, facility_id, effective_date)
    quantity = _quantity(item, quantity)
    if not reservation_key or not source_reference or not reason:
        raise ValueError("reservation key, source reference and reason are required")
    location = _get_location(session, run, facility_id, location_code)
    existing = session.scalar(select(InventoryReservation).where(
        InventoryReservation.run_id == run.id,
        InventoryReservation.reservation_key == reservation_key,
    ))
    if existing is not None:
        first = session.scalar(select(InventoryReservationEvent).where(
            InventoryReservationEvent.reservation_id == existing.id,
            InventoryReservationEvent.action == "reserve",
        ).order_by(InventoryReservationEvent.effective_date, InventoryReservationEvent.id))
        if (
            existing.item_id != item.id or existing.facility_id != facility_id
            or existing.location_id != location.id or existing.source_reference != source_reference
            or existing.created_date != effective_date or first is None
            or first.quantity != quantity or first.reason != reason
        ):
            raise ValueError("reservation key was reused with different input")
        return existing.id
    _check_chronology(session, run, effective_date)
    pool, location_balance = _pool_and_location(session, run, item, facility_id, location)
    locked_pool = session.scalar(
        select(InventoryBalance).where(InventoryBalance.id == pool.id).with_for_update()
    )
    if locked_pool is None:
        raise ValueError("inventory balance disappeared during reservation")
    if quantity > _available(session, run, item, facility_id, location, location_balance, effective_date):
        raise InventoryAvailabilityError("reservation exceeds available non-quarantined inventory")
    reservation = InventoryReservation(
        run_id=run.id, item_id=item.id, facility_id=facility_id,
        location_id=location.id, reservation_key=reservation_key,
        source_reference=source_reference, created_date=effective_date,
    )
    session.add(reservation)
    session.flush()
    session.add(InventoryReservationEvent(
        run_id=run.id, reservation_id=reservation.id, action="reserve",
        effective_date=effective_date, idempotency_key=f"RESERVE:{reservation_key}",
        quantity=quantity, reason=reason,
    ))
    session.flush()
    return reservation.id


def release_inventory_reservation(
    session: Session, run_key: str, reservation_key: str,
    quantity: Decimal, effective_date: date, idempotency_key: str, reason: str,
) -> int:
    with session.begin():
        return release_inventory_reservation_in_transaction(
            session, run_key, reservation_key, quantity, effective_date,
            idempotency_key, reason,
        )


def release_inventory_reservation_in_transaction(
    session: Session, run_key: str, reservation_key: str,
    quantity: Decimal, effective_date: date, idempotency_key: str, reason: str,
) -> int:
    """Append a reservation release inside a caller-owned transaction."""
    if not session.in_transaction():
        raise RuntimeError("reservation transaction is not active")
    run = session.scalar(select(InventoryRun).where(InventoryRun.run_key == run_key))
    if run is None or run.run_type == "opening":
        raise ValueError("mutable inventory run not found")
    if effective_date < run.start_date or (run.end_date is not None and effective_date > run.end_date):
        raise ValueError("reservation release date is outside the inventory run")
    if not idempotency_key or not reason:
        raise ValueError("release idempotency key and reason are required")
    existing_event = session.scalar(select(InventoryReservationEvent).where(
        InventoryReservationEvent.run_id == run.id,
        InventoryReservationEvent.idempotency_key == idempotency_key,
    ))
    reservation = session.scalar(select(InventoryReservation).where(
        InventoryReservation.run_id == run.id,
        InventoryReservation.reservation_key == reservation_key,
    ).with_for_update())
    if reservation is None:
        raise ValueError(f"reservation not found: {reservation_key}")
    if existing_event is not None:
        if (existing_event.reservation_id != reservation.id or existing_event.action != "release"
                or existing_event.quantity != quantity or existing_event.effective_date != effective_date
                or existing_event.reason != reason):
            raise ValueError("reservation event idempotency key was reused with different input")
        return existing_event.id
    _check_chronology(session, run, effective_date)
    item = session.get(InventoryItem, reservation.item_id)
    quantity = _quantity(item, quantity)
    events = session.scalars(select(InventoryReservationEvent).where(
        InventoryReservationEvent.reservation_id == reservation.id,
        InventoryReservationEvent.effective_date <= effective_date,
    )).all()
    active = sum(
        (event.quantity if event.action == "reserve" else -event.quantity for event in events), ZERO)
    if quantity > active:
        raise ValueError("reservation release exceeds its active quantity")
    event = InventoryReservationEvent(
        run_id=run.id, reservation_id=reservation.id, action="release",
        effective_date=effective_date, idempotency_key=idempotency_key,
        quantity=quantity, reason=reason,
    )
    session.add(event)
    session.flush()
    return event.id
