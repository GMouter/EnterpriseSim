"""Dated purchasing prices, supplier selection and procurement run setup."""

import hashlib
import json
import math
import random
from datetime import date, timedelta
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.economics.models import EconomicObservation, EconomicRun
from enterprisesim.inventory.models import (
    InventoryItem,
    InventoryLocation,
    InventoryMovement,
    InventoryRun,
    InventoryWarehouse,
    WipBatch,
)
from enterprisesim.inventory.service import create_inventory_run, receive_inventory_in_transaction
from enterprisesim.manufacturing.models import Material, SupplierMaterial, SupplierProfile
from enterprisesim.manufacturing.models import FactoryProfile
from enterprisesim.models import Company, Facility, Supplier
from enterprisesim.procurement.config import ProcurementConfig, load_procurement_config, policy_json
from enterprisesim.procurement.models import (
    ProcurementRun,
    GoodsReceipt,
    InventoryReceiptPosting,
    PurchaseOrder,
    PurchaseOrderEvent,
    PurchaseOrderLine,
    PurchaseOrderLineEvent,
    PurchaseRequisition,
    SupplierCommercialProfile,
    SupplierSelection,
    SupplierVolumeDiscount,
)

D = Decimal
CENT = D(".01")
ZERO = D(0)
FX_QUANTUM = D(".0000000001")
UNIT_QUANTUM = D(".00000001")
PROCUREMENT_VERSION = "procurement-run-v1"


def _money(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("purchasing money values must be finite")
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _stable_fraction(*parts: str) -> Decimal:
    raw = hashlib.sha256("|".join(parts).encode("utf-8")).digest()
    return D(int.from_bytes(raw[:8], "big")) / D(2**64 - 1)


def _same_values(row, values: dict[str, object]) -> bool:
    return all(getattr(row, key) == value for key, value in values.items())


def seed_supplier_commercial_profiles(
    session: Session,
    company_name: str,
    config: ProcurementConfig | None = None,
) -> dict[str, object]:
    """Create reproducible version-1 profiles for existing eligible supply links."""
    config = config or load_procurement_config()
    reference_date = date.fromisoformat(config.reference_price_date)
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError(f"company not found: {company_name}")
        pairs = session.execute(
            select(SupplierMaterial, Supplier, SupplierProfile, Material)
            .join(Supplier, Supplier.id == SupplierMaterial.supplier_id)
            .join(SupplierProfile, SupplierProfile.supplier_id == Supplier.id)
            .join(Material, Material.id == SupplierMaterial.material_id)
            .where(Supplier.company_id == company.id)
            .order_by(SupplierProfile.code, Material.code)
        ).all()
        if not pairs:
            raise ValueError("company has no configured supplier-material relationships")
        created = 0
        for _, supplier, supplier_profile, material in pairs:
            u = _stable_fraction(supplier_profile.code, material.code, config.version)
            price_factor = (
                config.minimum_supplier_price_factor
                + u * (config.maximum_supplier_price_factor - config.minimum_supplier_price_factor)
            )
            adjustment = (
                config.supplier_price_adjustment_min
                + _stable_fraction(material.code, supplier_profile.code, "adjustment")
                * (config.supplier_price_adjustment_max - config.supplier_price_adjustment_min)
            )
            category = material.category.lower()
            energy_exposure = D("0.18") if category in {
                "electronic components", "sensors", "control boards", "electric motors"
            } else D("0.04")
            freight_fraction = (
                config.freight_fraction_min
                + _stable_fraction(supplier_profile.code, material.code, "freight")
                * (config.freight_fraction_max - config.freight_fraction_min)
            )
            increment = D(1) if material.unit == "each" else D("5")
            capacity_multiplier = (
                config.capacity_multiplier_min
                + _stable_fraction(supplier_profile.code, material.code, "capacity")
                * (config.capacity_multiplier_max - config.capacity_multiplier_min)
            )
            values = {
                "service_code": None,
                "supply_type": "material",
                "version": 1,
                "effective_from": reference_date,
                "effective_to": None,
                "reference_price_gbp": _money(material.purchase_price * price_factor),
                "transaction_currency": supplier.currency_code,
                "reference_price_date": reference_date,
                "price_sensitivity": (
                    supplier_profile.index_sensitivity * (D(".85") + u * D(".30"))
                ).quantize(D(".000001"), rounding=ROUND_HALF_UP),
                "supplier_adjustment": adjustment.quantize(D(".000001"), rounding=ROUND_HALF_UP),
                "energy_exposure": energy_exposure,
                "freight_gbp_per_unit": _money(material.purchase_price * freight_fraction),
                "freight_index_sensitivity": (
                    D(".80") + _stable_fraction(material.code, supplier_profile.code, "freight-index")
                    * D(".40")
                ).quantize(D(".000001"), rounding=ROUND_HALF_UP),
                "minimum_quantity": D(material.minimum_order),
                "quantity_increment": increment,
                "capacity_quantity": (
                    D(material.minimum_order) * capacity_multiplier
                ).quantize(D(".000001"), rounding=ROUND_HALF_UP),
                "capacity_period_days": 30,
                "lead_days": supplier_profile.lead_days,
                "lead_variability_days": min(
                    config.max_lead_variability_days,
                    1 + supplier_profile.lead_days % (config.max_lead_variability_days + 1),
                ),
                "delivery_reliability": supplier_profile.reliability,
                "quality_acceptance": supplier_profile.quality,
                "payment_days": supplier_profile.payment_days + (supplier.id % 3) * 15,
                "geographic_exposure": supplier_profile.region,
                "risk_classification": supplier_profile.risk,
                "available": True,
                "provenance": f"synthetic assumptions {config.version}",
            }
            existing = session.scalar(select(SupplierCommercialProfile).where(
                SupplierCommercialProfile.supplier_id == supplier.id,
                SupplierCommercialProfile.material_id == material.id,
                SupplierCommercialProfile.version == 1,
            ))
            if existing is None:
                existing = SupplierCommercialProfile(
                    supplier_id=supplier.id, material_id=material.id, **values,
                )
                session.add(existing)
                session.flush()
                for minimum, discount in ((D("100"), D(".015")), (D("500"), D(".035"))):
                    session.add(SupplierVolumeDiscount(
                        profile_id=existing.id, minimum_quantity=minimum,
                        discount_fraction=discount,
                    ))
                created += 1
            elif not _same_values(existing, values):
                raise ValueError(
                    f"existing supplier profile differs from version-1 assumptions: "
                    f"{supplier_profile.code}/{material.code}"
                )
        service_count = 0
        for supplier, supplier_profile in session.execute(
            select(Supplier, SupplierProfile)
            .join(SupplierProfile, SupplierProfile.supplier_id == Supplier.id)
            .where(Supplier.company_id == company.id)
            .order_by(SupplierProfile.code)
        ):
            supplier_number = int(supplier_profile.code.rsplit("-", 1)[-1])
            if supplier_number % 4:
                continue
            u = _stable_fraction(supplier_profile.code, "outsourced-machining", config.version)
            service_values = {
                "material_id": None,
                "service_code": "outsourced-machining",
                "supply_type": "outsourced_processing",
                "version": 1,
                "effective_from": reference_date,
                "effective_to": None,
                "reference_price_gbp": _money(D("850") + u * D("350")),
                "transaction_currency": supplier.currency_code,
                "reference_price_date": reference_date,
                "price_sensitivity": D(".45"),
                "supplier_adjustment": (
                    config.supplier_price_adjustment_min
                    + u * (config.supplier_price_adjustment_max
                           - config.supplier_price_adjustment_min)
                ).quantize(D(".000001"), rounding=ROUND_HALF_UP),
                "energy_exposure": D(".30"),
                "freight_gbp_per_unit": ZERO,
                "freight_index_sensitivity": ZERO,
                "minimum_quantity": D(1),
                "quantity_increment": D(1),
                "capacity_quantity": (D(10) + u * D(30)).quantize(D(".000001")),
                "capacity_period_days": 30,
                "lead_days": supplier_profile.lead_days,
                "lead_variability_days": min(config.max_lead_variability_days, 3),
                "delivery_reliability": supplier_profile.reliability,
                "quality_acceptance": supplier_profile.quality,
                "payment_days": supplier_profile.payment_days + (supplier.id % 3) * 15,
                "geographic_exposure": supplier_profile.region,
                "risk_classification": supplier_profile.risk,
                "available": True,
                "provenance": f"synthetic assumptions {config.version}",
            }
            existing_service = session.scalar(select(SupplierCommercialProfile).where(
                SupplierCommercialProfile.supplier_id == supplier.id,
                SupplierCommercialProfile.service_code == "outsourced-machining",
                SupplierCommercialProfile.version == 1,
            ))
            if existing_service is None:
                session.add(SupplierCommercialProfile(**service_values, supplier_id=supplier.id))
                service_count += 1
            elif not _same_values(existing_service, service_values):
                raise ValueError(f"existing outsourced-service profile differs: {supplier_profile.code}")
        service_total = len(session.scalars(select(SupplierCommercialProfile).where(
            SupplierCommercialProfile.supply_type == "outsourced_processing",
            SupplierCommercialProfile.supplier_id.in_(
                select(Supplier.id).where(Supplier.company_id == company.id)
            ),
        )).all())
        return {
            "version": config.version,
            "reference_date": reference_date.isoformat(),
            "supplier_material_profiles": len(pairs),
            "created": created,
            "outsourced_processing_profiles": service_total,
            "outsourced_processing_created": service_count,
            "idempotent_replay": created == 0 and service_count == 0,
        }


def create_procurement_run(
    session: Session,
    company_name: str,
    name: str,
    inventory_run_key: str,
    economic_run_name: str,
    strategy: str,
    start_date: date,
    end_date: date | None,
    seed: int,
    config: ProcurementConfig | None = None,
) -> dict[str, object]:
    config = config or load_procurement_config()
    if strategy not in config.selection_policies:
        raise ValueError(f"unknown supplier selection policy: {strategy}")
    if not name or len(name) > 100 or end_date is not None and end_date < start_date:
        raise ValueError("invalid procurement run name or date range")
    selection_config = policy_json(config, strategy)
    config_hash = hashlib.sha256(selection_config.encode("utf-8")).hexdigest()
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        inventory = session.scalar(select(InventoryRun).where(
            InventoryRun.run_key == inventory_run_key,
            InventoryRun.company_id == company.id if company is not None else False,
        ))
        economic = session.scalar(select(EconomicRun).where(EconomicRun.name == economic_run_name))
        if company is None or inventory is None or economic is None:
            raise ValueError("company, inventory run or economic run is missing")
        if inventory.run_type == "opening":
            raise ValueError("procurement requires a separate operational or demonstration inventory run")
        if inventory.start_date > start_date or (
            inventory.end_date is not None and (end_date is None or inventory.end_date < end_date)
        ):
            raise ValueError("procurement dates are not contained by the linked inventory run")
        if inventory.source_fingerprint is not None:
            raise ValueError("procurement inventory run must be an isolated empty run")
        economic_months = session.scalars(select(EconomicObservation.month).where(
            EconomicObservation.run_id == economic.id
        )).all()
        if (not economic_months or min(economic_months) > start_date
                or end_date is not None and max(economic_months) < end_date):
            raise ValueError("linked economic run does not cover the procurement date range")
        economic_rows = session.scalars(select(EconomicObservation).where(
            EconomicObservation.run_id == economic.id,
            EconomicObservation.month <= (end_date or start_date),
        ).order_by(EconomicObservation.month, EconomicObservation.variable_code)).all()
        supplier_profiles = session.scalars(
            select(SupplierCommercialProfile)
            .join(Supplier, Supplier.id == SupplierCommercialProfile.supplier_id)
            .where(
                Supplier.company_id == company.id,
                SupplierCommercialProfile.effective_from <= start_date,
                (SupplierCommercialProfile.effective_to.is_(None)
                 | (SupplierCommercialProfile.effective_to >= start_date)),
            )
            .order_by(SupplierCommercialProfile.supplier_id, SupplierCommercialProfile.material_id,
                      SupplierCommercialProfile.version)
        ).all()
        if not supplier_profiles:
            raise ValueError("supplier commercial profiles must be seeded before creating a procurement run")
        if session.scalar(select(InventoryMovement.id).where(
            InventoryMovement.run_id == inventory.id
        ).limit(1)) is not None or session.scalar(select(WipBatch.id).where(
            WipBatch.run_id == inventory.id
        ).limit(1)) is not None:
            raise ValueError("procurement requires an empty, isolated inventory run")
        existing = session.scalar(select(ProcurementRun).where(
            ProcurementRun.company_id == company.id, ProcurementRun.name == name
        ))
        fingerprint_source = {
            "inventory": [
                inventory.run_key, inventory.start_date.isoformat(),
                None if inventory.end_date is None else inventory.end_date.isoformat(),
            ],
            "economic_run": [economic.name, economic.mode, economic.config_json, economic.seed],
            "economic_observations": [
                [row.month.isoformat(), row.variable_code, row.value, row.observation_date.isoformat(),
                 None if row.release_date is None else row.release_date.isoformat()]
                for row in economic_rows
            ],
            "supplier_profiles": [
                [row.supplier_id, row.material_id, row.version, row.effective_from.isoformat(),
                 None if row.effective_to is None else row.effective_to.isoformat(),
                 str(row.reference_price_gbp), row.transaction_currency, str(row.price_sensitivity),
                 str(row.supplier_adjustment), str(row.capacity_quantity), row.capacity_period_days,
                 row.lead_days, row.lead_variability_days, str(row.delivery_reliability),
                 str(row.quality_acceptance)]
                for row in supplier_profiles
            ],
            "seed": seed,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_source, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if existing is not None:
            expected = (inventory.id, economic.id, strategy, seed, start_date, end_date, config_hash, fingerprint)
            actual = (
                existing.inventory_run_id, existing.economic_run_id, existing.strategy, existing.seed,
                existing.start_date, existing.end_date, existing.configuration_hash,
                existing.inventory_fingerprint,
            )
            if actual != expected:
                raise ValueError("procurement run name exists with different inputs")
            return {"run": name, "id": existing.id, "idempotent_replay": True}
        run = ProcurementRun(
            company_id=company.id, inventory_run_id=inventory.id, economic_run_id=economic.id,
            name=name, strategy=strategy, seed=seed, start_date=start_date, end_date=end_date,
            configuration_version=config.version, configuration_hash=config_hash,
            configuration_json=selection_config, inventory_fingerprint=fingerprint, state="created",
        )
        session.add(run)
        session.flush()
        return {"run": name, "id": run.id, "idempotent_replay": False}


def create_requisition(
    session: Session,
    run_name: str,
    reference: str,
    request_date: date,
    required_date: date,
    facility_id: int,
    item_code: str,
    quantity: Decimal,
    priority: str,
    reason: str,
    originating_reference: str | None = None,
) -> int:
    with session.begin():
        return create_requisition_in_transaction(
            session, run_name, reference, request_date, required_date, facility_id,
            item_code, quantity, priority, reason, originating_reference,
        )


def create_requisition_in_transaction(
    session: Session,
    run_name: str,
    reference: str,
    request_date: date,
    required_date: date,
    facility_id: int,
    item_code: str,
    quantity: Decimal,
    priority: str,
    reason: str,
    originating_reference: str | None = None,
) -> int:
    """Create a requisition inside a caller-owned transaction."""
    if not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity <= 0:
        raise ValueError("requisition quantity must be a positive finite Decimal")
    if not reference or not reason or priority not in {"low", "normal", "high", "critical"}:
        raise ValueError("requisition reference, valid priority and reason are required")
    if required_date < request_date:
        raise ValueError("required delivery date precedes requisition date")
    run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
    if run is None:
        raise ValueError(f"procurement run not found: {run_name}")
    if request_date < run.start_date or (run.end_date is not None and required_date > run.end_date):
        raise ValueError("requisition dates are outside the procurement run")
    company_facility = session.get(Facility, facility_id)
    if company_facility is None or company_facility.company_id != run.company_id:
        raise ValueError("requisition facility does not belong to the procurement company")
    item = session.scalar(select(InventoryItem).where(
        InventoryItem.company_id == run.company_id,
        InventoryItem.item_code == item_code,
    ))
    if item is None or item.source_type != "material" or item.material_id is None:
        raise ValueError("purchase requisitions must reference a physical inventory material")
    unit = session.get(Material, item.material_id).unit
    if unit != item.unit:
        raise ValueError("material and inventory item units are incompatible")
    quantum = D(1).scaleb(-item.quantity_scale)
    if quantity.quantize(quantum, rounding=ROUND_HALF_UP) != quantity:
        raise ValueError(f"requisition quantity has more than {item.quantity_scale} decimal places")
    existing = session.scalar(select(PurchaseRequisition).where(
        PurchaseRequisition.run_id == run.id, PurchaseRequisition.reference == reference
    ))
    expected = (
        request_date, required_date, facility_id, item.id, quantity, unit, priority, reason,
        originating_reference,
    )
    if existing is not None:
        actual = (
            existing.request_date, existing.required_date, existing.facility_id,
            existing.inventory_item_id, existing.quantity, existing.unit, existing.priority,
            existing.reason, existing.originating_reference,
        )
        if actual != expected:
            raise ValueError("requisition reference already exists with different input")
        return existing.id
    requisition = PurchaseRequisition(
        run_id=run.id, reference=reference, request_date=request_date, required_date=required_date,
        facility_id=facility_id, inventory_item_id=item.id, quantity=quantity, unit=unit,
        priority=priority, reason=reason, originating_reference=originating_reference,
    )
    session.add(requisition)
    session.flush()
    return requisition.id


def create_demonstration_requisitions(
    session: Session,
    run_name: str,
) -> dict[str, object]:
    """Create the same twelve dated material requirements in each strategy branch."""
    materials = (
        ("MAT-001", D("3000"), "critical"),
        ("MAT-006", D("100"), "high"),
        ("MAT-011", D("100"), "normal"),
        ("MAT-016", D("100"), "normal"),
        ("MAT-021", D("100"), "normal"),
        ("MAT-026", D("100"), "normal"),
        ("MAT-031", D("100"), "high"),
        ("MAT-036", D("100"), "normal"),
        ("MAT-041", D("100"), "normal"),
        ("MAT-046", D("100"), "normal"),
        ("MAT-051", D("100"), "high"),
        ("MAT-056", D("100"), "normal"),
    )
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        if run is None:
            raise ValueError(f"procurement run not found: {run_name}")
        if (run.start_date, run.end_date) != (date(2026, 1, 1), date(2026, 3, 31)):
            raise ValueError("the reference procurement demonstration requires the 2026 Q1 horizon")
        facilities = {
            profile.code: profile.facility_id
            for profile in session.scalars(select(FactoryProfile))
            if session.get(Facility, profile.facility_id).company_id == run.company_id
        }
        if not {"A", "B"} <= facilities.keys():
            raise ValueError("reference procurement demonstration requires both manufacturing facilities")
        existing = session.scalars(select(PurchaseRequisition).where(
            PurchaseRequisition.run_id == run.id
        )).all()
        if existing:
            if len(existing) != len(materials):
                raise ValueError("procurement demonstration already has a different requisition population")
            return {"run": run_name, "requisitions": len(existing), "idempotent_replay": True}
        created = 0
        for index, (material_code, quantity, priority) in enumerate(materials):
            item = session.scalar(select(InventoryItem).where(
                InventoryItem.company_id == run.company_id,
                InventoryItem.item_code == f"MAT:{material_code}",
            ))
            if item is None:
                raise ValueError(f"inventory item master is missing: MAT:{material_code}")
            request_date = run.start_date
            required_date = date(2026, 2, 20)
            facility_code = "A" if index < 6 else "B"
            req = PurchaseRequisition(
                run_id=run.id,
                reference=f"DEMO-{material_code}-{facility_code}",
                request_date=request_date,
                required_date=required_date,
                facility_id=facilities[facility_code],
                inventory_item_id=item.id,
                quantity=quantity,
                unit=item.unit,
                priority=priority,
                reason="Synthetic representative Q1 procurement demonstration requirement",
                originating_reference=None,
            )
            session.add(req)
            created += 1
        session.flush()
        return {"run": run_name, "requisitions": created, "idempotent_replay": False}


def _economic_observation(
    session: Session, economic: EconomicRun, code: str, when: date,
) -> EconomicObservation:
    rows = session.scalars(select(EconomicObservation).where(
        EconomicObservation.run_id == economic.id,
        EconomicObservation.variable_code == code,
        EconomicObservation.month <= when,
        EconomicObservation.observation_date <= when,
    ).order_by(EconomicObservation.month, EconomicObservation.observation_date)).all()
    available = [
        row for row in rows
        if row.release_date is not None and row.release_date <= when
        or row.release_date is None and economic.mode != "historical"
    ]
    if not available:
        raise ValueError(f"missing point-in-time procurement economic input {code} at {when}")
    result = max(available, key=lambda row: (row.month, row.observation_date, row.release_date or row.month))
    if not math.isfinite(result.value) or result.value <= 0:
        raise ValueError(f"invalid positive economic observation: {code}")
    return result


def calculate_supplier_price(
    session: Session,
    profile: SupplierCommercialProfile,
    material: Material,
    economic: EconomicRun,
    when: date,
    quantity: Decimal,
    config: ProcurementConfig | None = None,
) -> dict[str, object]:
    config = config or load_procurement_config()
    if profile.supply_type != "material" or profile.material_id != material.id:
        raise ValueError("supplier profile is not eligible for this material")
    if not profile.effective_from <= when or profile.effective_to is not None and when > profile.effective_to:
        raise ValueError("supplier profile is not effective on the price date")
    if quantity <= 0 or not quantity.is_finite():
        raise ValueError("price quantity must be positive and finite")
    price_index = _economic_observation(session, economic, material.economic_index, when)
    price_ratio = D(str(price_index.value)) / config.price_index_base
    energy_observation = None
    energy_ratio = D(1)
    if profile.energy_exposure:
        energy_observation = _economic_observation(session, economic, "electricity_index", when)
        energy_ratio = D(str(energy_observation.value)) / config.price_index_base
    freight_observation = _economic_observation(session, economic, "freight_index", when)
    freight_ratio = D(str(freight_observation.value)) / config.price_index_base
    index_effect = profile.price_sensitivity * (price_ratio - 1)
    energy_effect = profile.energy_exposure * (energy_ratio - 1)
    base = profile.reference_price_gbp
    economic_adjustment = base * (index_effect + energy_effect)
    supplier_adjustment = base * profile.supplier_adjustment
    before_discount = base + economic_adjustment + supplier_adjustment
    if before_discount <= 0:
        raise ValueError("economic and supplier adjustments produce a nonpositive purchase price")
    bands = session.scalars(select(SupplierVolumeDiscount).where(
        SupplierVolumeDiscount.profile_id == profile.id
    ).order_by(SupplierVolumeDiscount.minimum_quantity)).all()
    discount = max(
        (row.discount_fraction for row in bands if quantity >= row.minimum_quantity),
        default=ZERO,
    )
    gbp_unit = _money(before_discount * (1 - discount))
    freight_index_effect = profile.freight_gbp_per_unit * profile.freight_index_sensitivity * (
        freight_ratio - 1
    )
    freight_unit = _money(profile.freight_gbp_per_unit + freight_index_effect)
    if freight_unit < 0:
        raise ValueError("economic freight adjustment produces a negative freight cost")
    currency = profile.transaction_currency
    fx_rate = D(1)
    fx_date = when
    fx_observation = None
    if currency != "GBP":
        if currency not in {"EUR", "USD"}:
            raise ValueError(f"unsupported supplier transaction currency: {currency}")
        fx_observation = _economic_observation(
            session, economic, "gbp_eur" if currency == "EUR" else "gbp_usd", when
        )
        # Existing economic convention is foreign-currency units per GBP.
        fx_rate = D(str(fx_observation.value)).quantize(FX_QUANTUM, rounding=ROUND_HALF_UP)
        fx_date = fx_observation.observation_date
    transaction_unit = (gbp_unit * fx_rate).quantize(UNIT_QUANTUM, rounding=ROUND_HALF_UP)
    transaction_total = _money(transaction_unit * quantity)
    gbp_goods_value = _money(transaction_total / fx_rate)
    freight_total = _money(freight_unit * quantity)
    return {
        "material_code": material.code,
        "economic_observation": price_index.id,
        "economic_observation_date": price_index.observation_date.isoformat(),
        "economic_adjustment_gbp_per_unit": str(_money(economic_adjustment)),
        "supplier_adjustment_gbp_per_unit": str(_money(supplier_adjustment)),
        "volume_discount_fraction": str(discount),
        "gbp_unit_price": str(gbp_unit),
        "transaction_currency": currency,
        "transaction_unit_price": str(transaction_unit),
        "transaction_value": str(transaction_total),
        "order_date_gbp_equivalent": str(gbp_goods_value),
        "fx_rate_quote_per_gbp": str(fx_rate),
        "fx_observation_date": fx_date.isoformat(),
        "fx_observation_id": None if fx_observation is None else fx_observation.id,
        "freight_index_observation": freight_observation.id,
        "freight_gbp_per_unit": str(freight_unit),
        "freight_gbp": str(freight_total),
        "landed_gbp_per_unit": str(_money(gbp_unit + freight_unit)),
    }


def _capacity_period(when: date, period_days: int) -> date:
    epoch = date(2000, 1, 1)
    return epoch + timedelta(days=((when - epoch).days // period_days) * period_days)


def select_suppliers(
    session: Session,
    run_name: str,
    config: ProcurementConfig | None = None,
    overrides: dict[str, tuple[str, str]] | None = None,
) -> dict[str, object]:
    config = config or load_procurement_config()
    overrides = overrides or {}
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        if run is None:
            raise ValueError(f"procurement run not found: {run_name}")
        requisitions = session.scalars(select(PurchaseRequisition).where(
            PurchaseRequisition.run_id == run.id
        ).order_by(PurchaseRequisition.required_date, PurchaseRequisition.request_date,
                   PurchaseRequisition.reference)).all()
        if not requisitions:
            raise ValueError("procurement run has no requisitions")
        existing = session.scalars(select(SupplierSelection).where(
            SupplierSelection.run_id == run.id
        )).all()
        if existing:
            if overrides:
                raise ValueError("supplier selections already exist; create a new procurement run for overrides")
            covered = {row.requisition_id for row in existing}
            if covered == {req.id for req in requisitions}:
                return _selection_summary(run, requisitions, existing, replay=True)
            raise ValueError("partial supplier selection exists; refusing to mutate a partial strategy run")
        economic = session.get(EconomicRun, run.economic_run_id)
        policy = config.selection_policies[run.strategy]
        supplier_rows = session.execute(
            select(Supplier, SupplierProfile)
            .join(SupplierProfile, SupplierProfile.supplier_id == Supplier.id)
            .where(Supplier.company_id == run.company_id)
        ).all()
        suppliers = {row.id: (row, profile) for row, profile in supplier_rows}
        profile_rows = session.scalars(
            select(SupplierCommercialProfile)
            .join(Supplier, Supplier.id == SupplierCommercialProfile.supplier_id)
            .where(Supplier.company_id == run.company_id)
            .order_by(SupplierCommercialProfile.supplier_id, SupplierCommercialProfile.id)
        ).all()
        profiles_by_material: dict[int, list[SupplierCommercialProfile]] = {}
        for profile in profile_rows:
            if profile.supply_type == "material" and profile.material_id is not None:
                profiles_by_material.setdefault(profile.material_id, []).append(profile)
        capacity_used: dict[tuple[int, date], Decimal] = {}
        created: list[SupplierSelection] = []
        eligible_total = ZERO
        unfulfilled_total = ZERO
        for req in requisitions:
            item = session.get(InventoryItem, req.inventory_item_id)
            material = session.get(Material, item.material_id)
            profiles = profiles_by_material.get(material.id, [])
            candidates: list[dict[str, object]] = []
            ineligible_reasons: list[str] = []
            supplier_override = overrides.get(req.reference)
            if supplier_override and not supplier_override[1].strip():
                raise ValueError("supplier override requires a nonempty reason code")
            for profile in profiles:
                supplier, supplier_master = suppliers[profile.supplier_id]
                reason = "eligible"
                period = _capacity_period(req.request_date, profile.capacity_period_days)
                capacity_key = (profile.id, period)
                available_capacity = profile.capacity_quantity - capacity_used.get(capacity_key, ZERO)
                if not profile.available or not profile.effective_from <= req.request_date or (
                    profile.effective_to is not None and req.request_date > profile.effective_to
                ):
                    reason = "supplier_unavailable"
                elif profile.transaction_currency not in {"GBP", "EUR", "USD"}:
                    reason = "unsupported_currency"
                elif req.unit != item.unit or req.unit != material.unit:
                    reason = "unit_mismatch"
                elif available_capacity < profile.minimum_quantity:
                    reason = "capacity_below_minimum"
                else:
                    max_alloc = min(req.quantity, available_capacity)
                    max_alloc = (max_alloc / profile.quantity_increment).to_integral_value(
                        rounding=ROUND_FLOOR
                    ) * profile.quantity_increment
                    if max_alloc < profile.minimum_quantity:
                        reason = "minimum_order_or_increment"
                if reason != "eligible":
                    ineligible_reasons.append(reason)
                    candidates.append({
                        "profile": profile, "supplier": supplier, "period": period,
                        "supplier_master": supplier_master,
                        "capacity_key": capacity_key, "available": available_capacity,
                        "reason": reason, "price": None,
                    })
                    continue
                price = calculate_supplier_price(
                    session, profile, material, economic, req.request_date, req.quantity, config
                )
                candidates.append({
                    "profile": profile, "supplier": supplier, "period": period,
                    "supplier_master": supplier_master,
                    "capacity_key": capacity_key, "available": available_capacity,
                    "reason": "eligible", "price": price,
                })
            eligible = [row for row in candidates if row["reason"] == "eligible"]
            if supplier_override:
                supplier_code, override_reason = supplier_override
                eligible = [row for row in eligible
                            if row["supplier_master"].code == supplier_code]
                if not eligible:
                    raise ValueError(
                        f"override supplier {supplier_code} is not eligible for requisition {req.reference}"
                    )
            if eligible:
                costs = [D(row["price"]["landed_gbp_per_unit"]) for row in eligible]
                leads = [D(row["profile"].lead_days) for row in eligible]
                min_cost, max_cost = min(costs), max(costs)
                min_lead, max_lead = min(leads), max(leads)
                scored = []
                prior_by_supplier: dict[int, Decimal] = {}
                for selection in created:
                    if selection.allocation_quantity:
                        prior_by_supplier[selection.supplier_id] = (
                            prior_by_supplier.get(selection.supplier_id, ZERO)
                            + selection.allocation_quantity
                        )
                prior_total = sum(prior_by_supplier.values(), ZERO)
                for row in eligible:
                    profile = row["profile"]
                    price = row["price"]
                    cost = D(price["landed_gbp_per_unit"])
                    cost_score = D(1) if max_cost == min_cost else (max_cost - cost) / (max_cost - min_cost)
                    lead = D(profile.lead_days)
                    lead_score = D(1) if max_lead == min_lead else (max_lead - lead) / (max_lead - min_lead)
                    diversification = D(1) if prior_total == 0 else (
                        D(1) - prior_by_supplier.get(profile.supplier_id, ZERO) / prior_total
                    )
                    components = {
                        "landed_cost": cost_score,
                        "lead_time": lead_score,
                        "delivery_reliability": profile.delivery_reliability,
                        "quality_performance": profile.quality_acceptance,
                        "diversification": diversification,
                    }
                    score = sum(
                        (getattr(policy, key) * value for key, value in components.items()), ZERO
                    ).quantize(D(".000001"), rounding=ROUND_HALF_UP)
                    scored.append((
                        score, cost, profile.lead_days, row["supplier_master"].code, row, components
                    ))
                scored.sort(key=lambda entry: (-entry[0], entry[1], entry[2], entry[3]))
                remaining = req.quantity
                for score, _, _, _, row, components in scored:
                    profile = row["profile"]
                    available = min(remaining, row["available"])
                    allocation = (available / profile.quantity_increment).to_integral_value(
                        rounding=ROUND_FLOOR
                    ) * profile.quantity_increment
                    if allocation < profile.minimum_quantity:
                        allocation = ZERO
                    if allocation:
                        price = calculate_supplier_price(
                            session, profile, material, economic, req.request_date, allocation, config
                        )
                        capacity_used[row["capacity_key"]] = (
                            capacity_used.get(row["capacity_key"], ZERO) + allocation
                        )
                        remaining -= allocation
                        eligible_total += allocation
                        status = "overridden" if supplier_override else "allocated"
                        reason_code = "authorised_supplier_override" if supplier_override else "highest_weighted_score"
                        override_reason = supplier_override[1] if supplier_override else None
                    else:
                        price = row["price"]
                        status = "not_selected"
                        reason_code = "capacity_or_increment_exhausted"
                        override_reason = None
                    selection = SupplierSelection(
                        run_id=run.id, requisition_id=req.id, supplier_id=profile.supplier_id,
                        profile_id=profile.id, allocation_quantity=allocation, score=score,
                        status=status, reason_code=reason_code, override_reason=override_reason,
                        price_snapshot_json=json.dumps(
                            {"price": price, "score_components": {
                                key: str(value) for key, value in components.items()
                            }},
                            sort_keys=True, separators=(",", ":"),
                        ),
                    )
                    session.add(selection)
                    session.flush()
                    created.append(selection)
                if remaining > 0:
                    unfulfilled_total += remaining
                    selection = SupplierSelection(
                        run_id=run.id, requisition_id=req.id, supplier_id=None, profile_id=None,
                        allocation_quantity=remaining, score=ZERO, status="unfulfilled",
                        reason_code="supplier_capacity_or_quantity_constraints",
                        override_reason=None, price_snapshot_json=json.dumps({
                            "unfulfilled_quantity": str(remaining),
                            "candidate_exceptions": sorted(set(ineligible_reasons)),
                        }, sort_keys=True, separators=(",", ":")),
                    )
                    session.add(selection)
                    session.flush()
                    created.append(selection)
            else:
                unfulfilled_total += req.quantity
                selection = SupplierSelection(
                    run_id=run.id, requisition_id=req.id, supplier_id=None, profile_id=None,
                    allocation_quantity=req.quantity, score=ZERO, status="unfulfilled",
                    reason_code="no_eligible_supplier",
                    override_reason=None, price_snapshot_json=json.dumps({
                        "unfulfilled_quantity": str(req.quantity),
                        "candidate_exceptions": sorted(set(ineligible_reasons)),
                    }, sort_keys=True, separators=(",", ":")),
                )
                session.add(selection)
                session.flush()
                created.append(selection)
            if supplier_override and remaining > 0:
                raise ValueError(f"authorised supplier override cannot fully satisfy {req.reference}")
        run.state = "selected"
        return _selection_summary(run, requisitions, created, replay=False,
                                  eligible_total=eligible_total, unfulfilled_total=unfulfilled_total)


def _selection_summary(
    run: ProcurementRun,
    requisitions: list[PurchaseRequisition],
    selections: list[SupplierSelection],
    replay: bool,
    eligible_total: Decimal | None = None,
    unfulfilled_total: Decimal | None = None,
) -> dict[str, object]:
    if eligible_total is None:
        eligible_total = sum(
            (row.allocation_quantity for row in selections if row.status in {"allocated", "overridden"}),
            ZERO,
        )
    if unfulfilled_total is None:
        unfulfilled_total = sum(
            (row.allocation_quantity for row in selections if row.status == "unfulfilled"), ZERO
        )
    return {
        "run": run.name,
        "strategy": run.strategy,
        "requisitions": len(requisitions),
        "supplier_allocations": sum(row.status in {"allocated", "overridden"} for row in selections),
        "allocated_quantity": str(eligible_total),
        "unfulfilled_quantity": str(unfulfilled_total),
        "idempotent_replay": replay,
    }


def generate_purchase_orders(session: Session, run_name: str) -> dict[str, object]:
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        if run is None:
            raise ValueError(f"procurement run not found: {run_name}")
        existing_orders = session.scalars(select(PurchaseOrder).where(
            PurchaseOrder.run_id == run.id
        ).order_by(PurchaseOrder.reference)).all()
        selections = session.scalars(select(SupplierSelection).where(
            SupplierSelection.run_id == run.id
        ).order_by(SupplierSelection.requisition_id, SupplierSelection.id)).all()
        if not selections:
            raise ValueError("supplier selection must be completed before purchase orders are generated")
        if existing_orders:
            if run.state not in {"submitted", "receiving", "complete"}:
                raise ValueError("purchase orders exist in an inconsistent procurement run state")
            return {
                "run": run_name,
                "purchase_orders": len(existing_orders),
                "purchase_order_lines": len(session.scalars(select(PurchaseOrderLine).where(
                    PurchaseOrderLine.run_id == run.id
                )).all()),
                "idempotent_replay": True,
            }
        requisitions = {
            row.id: row for row in session.scalars(select(PurchaseRequisition).where(
                PurchaseRequisition.run_id == run.id
            ))
        }
        coverage: dict[int, Decimal] = {}
        for selection in selections:
            coverage[selection.requisition_id] = (
                coverage.get(selection.requisition_id, ZERO) + selection.allocation_quantity
            )
        for req_id, req in requisitions.items():
            if coverage.get(req_id, ZERO) != req.quantity:
                raise ValueError(f"supplier allocations do not reconcile to requisition {req.reference}")
        allocated = [row for row in selections
                     if row.status in {"allocated", "overridden"} and row.allocation_quantity > 0]
        if not allocated:
            run.state = "selected"
            return {"run": run_name, "purchase_orders": 0, "purchase_order_lines": 0,
                    "idempotent_replay": False}
        grouped: dict[tuple[int, int, date, str], list[SupplierSelection]] = {}
        for selection in allocated:
            req = requisitions[selection.requisition_id]
            profile = session.get(SupplierCommercialProfile, selection.profile_id)
            if profile is None or profile.supply_type != "material":
                raise ValueError("selected supplier commercial profile is missing or not a material supplier")
            key = (selection.supplier_id, req.facility_id, req.request_date, profile.transaction_currency)
            grouped.setdefault(key, []).append(selection)
        order_count = 0
        line_count = 0
        sequence = 0
        for key, group in sorted(grouped.items(), key=lambda entry: entry[0]):
            supplier_id, facility_id, order_date, currency = key
            supplier_profile = session.get(SupplierProfile, supplier_id)
            if supplier_profile is None:
                raise ValueError("supplier payment profile is missing")
            sequence += 1
            reference = f"PO-{run.id:04d}-{sequence:04d}"
            order = PurchaseOrder(
                run_id=run.id, reference=reference, supplier_id=supplier_id,
                facility_id=facility_id, order_date=order_date, currency_code=currency,
                payment_days=max(
                    session.get(SupplierCommercialProfile, row.profile_id).payment_days
                    for row in group
                ),
                status="submitted",
            )
            session.add(order)
            session.flush()
            for selection in sorted(group, key=lambda row: row.id):
                req = requisitions[selection.requisition_id]
                profile = session.get(SupplierCommercialProfile, selection.profile_id)
                item = session.get(InventoryItem, req.inventory_item_id)
                snapshot = json.loads(selection.price_snapshot_json)
                price = snapshot.get("price")
                if not isinstance(price, dict):
                    raise ValueError(f"supplier selection price is missing: {req.reference}")
                quantity = selection.allocation_quantity
                expected_date = order_date + timedelta(days=profile.lead_days)
                transaction_value = D(price["transaction_value"])
                order_gbp_value = D(price["order_date_gbp_equivalent"])
                line_ref = f"{reference}-L{line_count + 1:03d}"
                line = PurchaseOrderLine(
                    run_id=run.id, order_id=order.id, selection_id=selection.id,
                    requisition_id=req.id, profile_id=profile.id, inventory_item_id=item.id,
                    reference=line_ref, order_date=order_date, required_date=req.required_date,
                    expected_date=expected_date, ordered_quantity=quantity, unit=req.unit,
                    unit_transaction_price=D(price["transaction_unit_price"]),
                    transaction_value=transaction_value,
                    unit_gbp_equivalent=(
                        order_gbp_value / quantity
                    ).quantize(D(".0000000001"), rounding=ROUND_HALF_UP),
                    order_date_gbp_value=_money(order_gbp_value),
                    fx_rate=D(price["fx_rate_quote_per_gbp"]),
                    fx_observation_date=date.fromisoformat(price["fx_observation_date"]),
                    freight_gbp=_money(D(price["freight_gbp"])),
                    price_components_json=json.dumps(
                        snapshot, sort_keys=True, separators=(",", ":")
                    ),
                )
                session.add(line)
                line_count += 1
            session.add_all([
                PurchaseOrderEvent(
                    run_id=run.id, order_id=order.id, action="created", event_date=order_date,
                    idempotency_key=f"{reference}:created", reason="selected requisition allocations",
                ),
                PurchaseOrderEvent(
                    run_id=run.id, order_id=order.id, action="submitted", event_date=order_date,
                    idempotency_key=f"{reference}:submitted", reason="synthetic order submission",
                ),
            ])
            order_count += 1
        run.state = "submitted"
        return {
            "run": run_name,
            "purchase_orders": order_count,
            "purchase_order_lines": line_count,
            "idempotent_replay": False,
        }


def cancel_purchase_order_line(
    session: Session,
    run_name: str,
    line_reference: str,
    quantity: Decimal,
    event_date: date,
    idempotency_key: str,
    reason: str,
) -> int:
    if not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity <= 0:
        raise ValueError("cancellation quantity must be a positive finite Decimal")
    if not idempotency_key or not reason:
        raise ValueError("cancellation requires an idempotency key and reason")
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        line = session.scalar(select(PurchaseOrderLine).where(
            PurchaseOrderLine.run_id == run.id if run is not None else False,
            PurchaseOrderLine.reference == line_reference,
        ))
        if run is None or line is None:
            raise ValueError("purchase order line or procurement run not found")
        if event_date < run.start_date or run.end_date is not None and event_date > run.end_date:
            raise ValueError("cancellation date is outside the procurement run")
        duplicate = session.scalar(select(PurchaseOrderLineEvent).where(
            PurchaseOrderLineEvent.run_id == run.id,
            PurchaseOrderLineEvent.idempotency_key == idempotency_key,
        ))
        if duplicate is not None:
            if (duplicate.line_id, duplicate.quantity, duplicate.event_date, duplicate.reason) != (
                line.id, quantity, event_date, reason
            ):
                raise ValueError("cancellation idempotency key was reused with different input")
            return duplicate.id
        if run.delivery_simulated_through is not None and event_date < run.delivery_simulated_through:
            raise ValueError("purchase order cancellation cannot be backdated after delivery simulation")
        latest = session.scalar(select(PurchaseOrderLineEvent.event_date).where(
            PurchaseOrderLineEvent.run_id == run.id
        ).order_by(PurchaseOrderLineEvent.event_date.desc()).limit(1))
        if latest is not None and event_date < latest:
            raise ValueError("procurement events must be recorded chronologically")
        receipts = session.scalars(select(GoodsReceipt).where(
            GoodsReceipt.line_id == line.id,
            GoodsReceipt.actual_date <= event_date,
            GoodsReceipt.simulated_at <= event_date,
        )).all()
        cancellations = session.scalars(select(PurchaseOrderLineEvent).where(
            PurchaseOrderLineEvent.line_id == line.id,
            PurchaseOrderLineEvent.event_date <= event_date,
        )).all()
        received = sum((row.delivered_quantity for row in receipts), ZERO)
        cancelled = sum((row.quantity for row in cancellations), ZERO)
        if quantity > line.ordered_quantity - received - cancelled:
            raise ValueError("cancellation exceeds outstanding unreceived quantity")
        item = session.get(InventoryItem, line.inventory_item_id)
        quantum = D(1).scaleb(-item.quantity_scale)
        if quantity.quantize(quantum, rounding=ROUND_HALF_UP) != quantity:
            raise ValueError("cancellation quantity is incompatible with item precision")
        row = PurchaseOrderLineEvent(
            run_id=run.id, line_id=line.id, action="cancelled", event_date=event_date,
            idempotency_key=idempotency_key, quantity=quantity, reason=reason,
        )
        session.add(row)
        session.flush()
        order = session.get(PurchaseOrder, line.order_id)
        order_lines = session.scalars(select(PurchaseOrderLine).where(
            PurchaseOrderLine.order_id == order.id
        )).all()
        line_ids = [item.id for item in order_lines]
        delivered_total = sum(session.scalars(select(GoodsReceipt.delivered_quantity).where(
            GoodsReceipt.line_id.in_(line_ids),
            GoodsReceipt.actual_date <= event_date,
            GoodsReceipt.simulated_at <= event_date,
        )).all(), ZERO) if line_ids else ZERO
        cancelled_total = sum(session.scalars(select(PurchaseOrderLineEvent.quantity).where(
            PurchaseOrderLineEvent.line_id.in_(line_ids),
            PurchaseOrderLineEvent.event_date <= event_date,
        )).all(), ZERO) if line_ids else ZERO
        ordered_total = sum((item.ordered_quantity for item in order_lines), ZERO)
        if delivered_total + cancelled_total >= ordered_total:
            order.status = "cancelled"
            if session.scalar(select(PurchaseOrderEvent.id).where(
                PurchaseOrderEvent.order_id == order.id,
                PurchaseOrderEvent.action == "cancelled",
            )) is None:
                session.add(PurchaseOrderEvent(
                    run_id=run.id, order_id=order.id, action="cancelled",
                    event_date=event_date,
                    idempotency_key=f"{order.reference}:cancelled",
                    reason="all outstanding line quantities were cancelled or received",
                ))
        return row.id


def _delivery_rng(seed: int, supplier_id: int, line_reference: str, sequence: int, stream: str):
    digest = hashlib.sha256(
        f"{seed}|{supplier_id}|{line_reference}|{sequence}|{stream}".encode("utf-8")
    ).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _quantity_step(quantity: Decimal, scale: int) -> Decimal:
    quantum = D(1).scaleb(-scale)
    return quantity.quantize(quantum, rounding=ROUND_HALF_UP)


def simulate_deliveries(
    session: Session, run_name: str, through_date: date,
) -> dict[str, object]:
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        if run is None:
            raise ValueError(f"procurement run not found: {run_name}")
        if through_date < run.start_date or run.end_date is not None and through_date > run.end_date:
            raise ValueError("delivery simulation date is outside the procurement run")
        if run.delivery_simulated_through is not None and through_date < run.delivery_simulated_through:
            raise ValueError("delivery simulation cannot be backdated after a later simulation")
        lines = session.scalars(select(PurchaseOrderLine).where(
            PurchaseOrderLine.run_id == run.id,
            PurchaseOrderLine.order_date <= through_date,
        ).order_by(PurchaseOrderLine.expected_date, PurchaseOrderLine.reference)).all()
        created = 0
        by_order: set[int] = set()
        for line in lines:
            order = session.get(PurchaseOrder, line.order_id)
            profile = session.get(SupplierCommercialProfile, line.profile_id)
            item = session.get(InventoryItem, line.inventory_item_id)
            prior_receipts = session.scalars(select(GoodsReceipt).where(
                GoodsReceipt.line_id == line.id,
                GoodsReceipt.simulated_at <= through_date,
            ).order_by(GoodsReceipt.sequence)).all()
            cancelled_rows = session.scalars(select(PurchaseOrderLineEvent).where(
                PurchaseOrderLineEvent.line_id == line.id,
                PurchaseOrderLineEvent.event_date <= through_date,
            )).all()
            cancelled = sum((row.quantity for row in cancelled_rows), ZERO)
            delivered = sum((row.delivered_quantity for row in prior_receipts), ZERO)
            remaining = line.ordered_quantity - cancelled - delivered
            if remaining <= 0:
                continue
            sequence = len(prior_receipts) + 1
            while remaining > 0:
                expected_date = line.expected_date + timedelta(days=14 * (sequence - 1))
                if expected_date > through_date:
                    break
                timing_rng = _delivery_rng(run.seed, order.supplier_id, line.reference, sequence, "timing")
                if D(str(timing_rng.random())) <= profile.delivery_reliability:
                    early_bound = min(2, profile.lead_variability_days)
                    offset = timing_rng.randint(-early_bound, 0) if early_bound else 0
                else:
                    offset = timing_rng.randint(1, max(1, profile.lead_variability_days) + 7)
                actual_date = max(line.order_date, expected_date + timedelta(days=offset))
                if prior_receipts:
                    actual_date = max(
                        actual_date,
                        max(row.actual_date for row in prior_receipts) + timedelta(days=1),
                    )
                if actual_date > through_date:
                    break
                item_scale = item.quantity_scale
                delivery_rng = _delivery_rng(
                    run.seed, order.supplier_id, line.reference, sequence, "quantity"
                )
                if sequence == 1 and delivery_rng.random() < 0.30 and remaining > 1:
                    share = D("0.55") + D(str(delivery_rng.random())) * D(".30")
                    quantity = _quantity_step(remaining * share, item_scale)
                    quantity = min(remaining, max(D(1).scaleb(-item_scale), quantity))
                else:
                    quantity = remaining
                quality_rng = _delivery_rng(
                    run.seed, order.supplier_id, line.reference, sequence, "quality"
                )
                accepted = quantity
                quarantined = ZERO
                rejected = ZERO
                quality_reason = "accepted_at_receipt"
                if D(str(quality_rng.random())) > profile.quality_acceptance:
                    defective_fraction = D(".10") + D(str(quality_rng.random())) * D(".40")
                    defective = min(
                        quantity,
                        max(D(1).scaleb(-item_scale), _quantity_step(quantity * defective_fraction, item_scale)),
                    )
                    accepted = quantity - defective
                    split = D(str(quality_rng.random()))
                    quarantined = _quantity_step(defective * split, item_scale)
                    rejected = defective - quarantined
                    quality_reason = "inspection_defect_quarantined_and_rejected"
                economic = session.get(EconomicRun, run.economic_run_id)
                currency = order.currency_code
                fx_rate = D(1)
                fx_date = actual_date
                if currency != "GBP":
                    if currency not in {"EUR", "USD"}:
                        raise ValueError(f"unsupported purchase order currency: {currency}")
                    fx_observation = _economic_observation(
                        session, economic, "gbp_eur" if currency == "EUR" else "gbp_usd",
                        actual_date,
                    )
                    fx_rate = D(str(fx_observation.value)).quantize(FX_QUANTUM, rounding=ROUND_HALF_UP)
                    fx_date = fx_observation.observation_date
                recognized_quantity = accepted + quarantined
                transaction_value = _money(line.unit_transaction_price * recognized_quantity)
                receipt_value = _money(transaction_value / fx_rate)
                prior_recognized = sum(
                    (row.accepted_quantity + row.quarantined_quantity for row in prior_receipts),
                    ZERO,
                )
                prior_freight = sum((row.freight_capitalized_gbp for row in prior_receipts), ZERO)
                cumulative_freight = _money(
                    line.freight_gbp * (prior_recognized + recognized_quantity)
                    / line.ordered_quantity
                )
                freight_capitalized = cumulative_freight - prior_freight
                if freight_capitalized < 0:
                    raise ValueError("freight allocation produced a negative receipt cost")
                receipt = GoodsReceipt(
                    run_id=run.id, order_id=order.id, line_id=line.id, sequence=sequence,
                    idempotency_key=f"{line.reference}:delivery:{sequence}",
                    expected_date=expected_date, actual_date=actual_date, simulated_at=through_date,
                    delivered_quantity=quantity, accepted_quantity=accepted,
                    quarantined_quantity=quarantined, rejected_quantity=rejected,
                    receipt_value_gbp=receipt_value, freight_capitalized_gbp=freight_capitalized,
                    fx_rate=fx_rate, fx_observation_date=fx_date, quality_reason=quality_reason,
                )
                session.add(receipt)
                session.flush()
                prior_receipts.append(receipt)
                remaining -= quantity
                sequence += 1
                created += 1
                by_order.add(order.id)
                if actual_date >= through_date:
                    break
        for order_id in by_order:
            order = session.get(PurchaseOrder, order_id)
            if session.scalar(select(PurchaseOrderEvent.id).where(
                PurchaseOrderEvent.order_id == order.id,
                PurchaseOrderEvent.action == "acknowledged",
            )) is None:
                session.add(PurchaseOrderEvent(
                    run_id=run.id, order_id=order.id, action="acknowledged",
                    event_date=through_date, idempotency_key=f"{order.reference}:acknowledged",
                    reason="supplier delivery outcome recorded",
                ))
            order_lines = session.scalars(select(PurchaseOrderLine).where(
                PurchaseOrderLine.order_id == order.id
            )).all()
            order_line_ids = [line.id for line in order_lines]
            received_quantity = sum(session.scalars(select(GoodsReceipt.delivered_quantity).where(
                GoodsReceipt.line_id.in_(order_line_ids),
                GoodsReceipt.actual_date <= through_date,
                GoodsReceipt.simulated_at <= through_date,
            )).all(), ZERO) if order_line_ids else ZERO
            cancelled_quantity = sum(session.scalars(select(PurchaseOrderLineEvent.quantity).where(
                PurchaseOrderLineEvent.line_id.in_(order_line_ids),
                PurchaseOrderLineEvent.event_date <= through_date,
            )).all(), ZERO) if order_line_ids else ZERO
            ordered_quantity = sum((line.ordered_quantity for line in order_lines), ZERO)
            lifecycle_action = None
            if received_quantity >= ordered_quantity:
                lifecycle_action = "fully_received"
                order.status = "fully_received"
            elif received_quantity + cancelled_quantity >= ordered_quantity:
                lifecycle_action = "cancelled"
                order.status = "cancelled"
            elif received_quantity > 0:
                lifecycle_action = "partially_received"
                order.status = "partially_received"
            else:
                order.status = "acknowledged"
            if lifecycle_action is not None and session.scalar(select(PurchaseOrderEvent.id).where(
                PurchaseOrderEvent.order_id == order.id,
                PurchaseOrderEvent.action == lifecycle_action,
            )) is None:
                session.add(PurchaseOrderEvent(
                    run_id=run.id, order_id=order.id, action=lifecycle_action,
                    event_date=through_date,
                    idempotency_key=f"{order.reference}:{lifecycle_action}",
                    reason="supplier delivery quantities reconciled",
                ))
        run.state = "receiving" if created else run.state
        run.delivery_simulated_through = through_date
        return {
            "run": run_name,
            "through_date": through_date.isoformat(),
            "new_delivery_events": created,
            "acknowledged_orders": len(by_order),
        }


def _allocate_receipt_value(total: Decimal, first_quantity: Decimal, second_quantity: Decimal):
    total = _money(total)
    combined = first_quantity + second_quantity
    if combined == 0:
        return ZERO, ZERO
    first = _money(total * first_quantity / combined)
    return first, total - first


def process_goods_receipts(
    session: Session, run_name: str, as_of: date,
) -> dict[str, object]:
    with session.begin():
        run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == run_name))
        if run is None:
            raise ValueError(f"procurement run not found: {run_name}")
        if as_of < run.start_date or run.end_date is not None and as_of > run.end_date:
            raise ValueError("goods receipt posting date is outside the procurement run")
        posted_ids = select(InventoryReceiptPosting.goods_receipt_id)
        receipts = session.scalars(select(GoodsReceipt).where(
            GoodsReceipt.run_id == run.id,
            GoodsReceipt.actual_date <= as_of,
            GoodsReceipt.simulated_at <= as_of,
            GoodsReceipt.id.not_in(posted_ids),
        ).order_by(GoodsReceipt.actual_date, GoodsReceipt.id)).all()
        inventory = session.get(InventoryRun, run.inventory_run_id)
        posted = 0
        accepted_value = ZERO
        quarantine_value = ZERO
        for receipt in receipts:
            line = session.get(PurchaseOrderLine, receipt.line_id)
            order = session.get(PurchaseOrder, receipt.order_id)
            item = session.get(InventoryItem, line.inventory_item_id)
            regular_type = (
                "material_storage" if item.category == "raw_materials" else "component_storage"
            )
            normal_location = session.scalar(
                select(InventoryLocation)
                .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
                .where(
                    InventoryWarehouse.company_id == run.company_id,
                    InventoryWarehouse.facility_id == order.facility_id,
                    InventoryLocation.location_type == regular_type,
                ).order_by(InventoryLocation.code).limit(1)
            )
            quarantine_location = session.scalar(
                select(InventoryLocation)
                .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
                .where(
                    InventoryWarehouse.company_id == run.company_id,
                    InventoryWarehouse.facility_id == order.facility_id,
                    InventoryLocation.location_type == "quality_quarantine",
                ).order_by(InventoryLocation.code).limit(1)
            )
            if normal_location is None or quarantine_location is None:
                raise ValueError("procurement facility is missing compatible inventory locations")
            recognized = receipt.accepted_quantity + receipt.quarantined_quantity
            goods_and_freight = receipt.receipt_value_gbp + receipt.freight_capitalized_gbp
            accepted_amount, quarantine_amount = _allocate_receipt_value(
                goods_and_freight, receipt.accepted_quantity, receipt.quarantined_quantity
            )
            accepted_movement = None
            quarantine_movement = None
            if receipt.accepted_quantity > 0:
                accepted_movement = receive_inventory_in_transaction(
                    session, inventory.run_key, item.item_code, order.facility_id,
                    normal_location.code, receipt.accepted_quantity,
                    accepted_amount / receipt.accepted_quantity, receipt.actual_date,
                    f"{receipt.idempotency_key}:accepted",
                    f"accepted goods receipt {line.reference}",
                    carrying_value_gbp=accepted_amount,
                )
            if receipt.quarantined_quantity > 0:
                quarantine_movement = receive_inventory_in_transaction(
                    session, inventory.run_key, item.item_code, order.facility_id,
                    quarantine_location.code, receipt.quarantined_quantity,
                    quarantine_amount / receipt.quarantined_quantity, receipt.actual_date,
                    f"{receipt.idempotency_key}:quarantine",
                    f"quality quarantine for receipt {line.reference}",
                    carrying_value_gbp=quarantine_amount,
                )
            posting = InventoryReceiptPosting(
                goods_receipt_id=receipt.id, posted_date=as_of,
                carrying_value_gbp=goods_and_freight if recognized else ZERO,
                freight_capitalized_gbp=receipt.freight_capitalized_gbp if recognized else ZERO,
                accepted_movement_id=accepted_movement,
                quarantine_movement_id=quarantine_movement,
            )
            session.add(posting)
            posted += 1
            accepted_value += accepted_amount
            quarantine_value += quarantine_amount
        if posted:
            run.state = "receiving"
        return {
            "run": run_name,
            "as_of": as_of.isoformat(),
            "goods_receipts_posted": posted,
            "accepted_inventory_value_gbp": str(_money(accepted_value)),
            "quarantined_inventory_value_gbp": str(_money(quarantine_value)),
            "idempotent_replay": posted == 0,
        }


def run_procurement_demonstration(
    session: Session,
    company_name: str,
    economic_run_name: str,
    run_prefix: str = "procurement-demo",
    config: ProcurementConfig | None = None,
) -> dict[str, object]:
    """Run matched 2026 Q1 procurement strategies against isolated stock branches."""
    from enterprisesim.procurement.reports import compare_procurement_strategies, procurement_snapshot

    config = config or load_procurement_config()
    start = date(2026, 1, 1)
    end = date(2026, 3, 31)
    seed_supplier_commercial_profiles(session, company_name, config)
    branches = []
    for strategy in ("cost-focused", "balanced", "resilience-focused"):
        run_name = f"{run_prefix}-{strategy}"
        inventory_key = f"{run_name}-inventory"
        create_inventory_run(session, company_name, inventory_key, start, "demonstration", end)
        create_procurement_run(
            session, company_name, run_name, inventory_key, economic_run_name, strategy,
            start, end, config.random_seed, config,
        )
        create_demonstration_requisitions(session, run_name)
        select_suppliers(session, run_name, config)
        generate_purchase_orders(session, run_name)
        simulate_deliveries(session, run_name, end)
        process_goods_receipts(session, run_name, end)
        branches.append(run_name)
    comparison = compare_procurement_strategies(session, branches, end)
    return {
        "demonstration": "synthetic 2026 Q1; no verified 2026 opening inventory",
        "economic_run": economic_run_name,
        "seed": config.random_seed,
        "runs": [procurement_snapshot(session, name, end) for name in branches],
        "comparison": comparison,
    }
