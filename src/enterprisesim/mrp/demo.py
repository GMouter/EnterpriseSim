"""Matched A/B/C MRP demonstration over the Phase 3B.6 reference backlog."""

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.service import (
    create_inventory_run,
    receive_inventory_in_transaction,
)
from enterprisesim.manufacturing.models import Material, ProductProfile
from enterprisesim.models import Product
from enterprisesim.mrp.config import MRPConfig, load_mrp_config
from enterprisesim.mrp.models import MRPOrderLine, MRPMaterialPlan, MRPRun
from enterprisesim.mrp.reports import compare_mrp_runs
from enterprisesim.mrp.service import plan_mrp, release_mrp_requisitions
from enterprisesim.procurement.config import load_procurement_config
from enterprisesim.procurement.service import (
    create_procurement_run,
    generate_purchase_orders,
    process_goods_receipts,
    seed_supplier_commercial_profiles,
    select_suppliers,
    simulate_deliveries,
)

D = Decimal


def _seed_factor_stock(
    session: Session,
    inventory_key: str,
    product_plan: list[MRPOrderLine],
    material_plan: list[MRPMaterialPlan],
    factor: Decimal,
    snapshot_date: date,
    sequence: int,
) -> int:
    items = {
        item.id: item for item in session.scalars(select(InventoryItem))
    }
    product_ids = {row.product_id for row in product_plan}
    profiles = {
        row.product_id: row for row in session.scalars(
            select(ProductProfile).where(ProductProfile.product_id.in_(product_ids))
        )
    } if product_ids else {}
    product_masters = {
        row.id: row for row in session.scalars(
            select(Product).where(Product.id.in_(product_ids))
        )
    } if product_ids else {}
    stock: dict[tuple[int, int], Decimal] = {}
    for row in product_plan:
        if row.credit_status != "approved" or row.eligibility != "approved":
            continue
        product = product_masters[row.product_id]
        profile = profiles[row.product_id]
        category = "finished_goods" if row.product_type == "manufactured" else "resale_inventory"
        item = next((
            candidate for candidate in items.values()
            if candidate.product_id == product.id and candidate.category == category
        ), None)
        if item is None or row.facility_id is None:
            continue
        required = (
            row.net_production_quantity if row.product_type == "manufactured"
            else row.outstanding_quantity
        )
        stock[(item.id, row.facility_id)] = stock.get((item.id, row.facility_id), D(0)) + required * factor

    for plan in material_plan:
        item = items[plan.inventory_item_id]
        covered = plan.gross_requirement + plan.safety_stock_target
        stock[(item.id, plan.facility_id)] = stock.get((item.id, plan.facility_id), D(0)) + covered * factor

    locations = session.execute(
        select(InventoryLocation, InventoryWarehouse)
        .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
        .order_by(InventoryWarehouse.facility_id, InventoryLocation.code)
    ).all()
    location_by_type: dict[tuple[int, str], str] = {}
    for location, warehouse in locations:
        location_by_type.setdefault((warehouse.facility_id, location.location_type), location.code)
    receipts: list[tuple[str, int, str, Decimal, Decimal, str]] = []
    for (item_id, facility_id), unrounded in sorted(stock.items()):
        item = items[item_id]
        quantum = D(1).scaleb(-item.quantity_scale)
        quantity = (unrounded).quantize(quantum, rounding=ROUND_HALF_UP)
        if quantity <= 0:
            continue
        if item.source_type == "material":
            material = session.get(Material, item.material_id)
            unit_cost = material.purchase_price
            location_type = "material_storage" if item.category == "raw_materials" else "component_storage"
        else:
            profile = profiles[item.product_id]
            unit_cost = profile.standard_cost
            location_type = "finished_goods"
        location_code = location_by_type.get((facility_id, location_type))
        if location_code is None:
            raise ValueError(f"demonstration inventory location is missing: {facility_id}/{location_type}")
        if unit_cost <= 0:
            raise ValueError(f"demonstration valuation is not positive for {item.item_code}")
        receipts.append((item.item_code, facility_id, location_code, quantity, unit_cost,
                         f"MRP-DEMO-{sequence:05d}"))
        sequence += 1
    session.commit()
    with session.begin():
        for item_code, facility_id, location_code, quantity, unit_cost, key in receipts:
            receive_inventory_in_transaction(
                session, inventory_key, item_code, facility_id, location_code, quantity,
                unit_cost, snapshot_date, key,
                "Synthetic 2026 MRP demonstration snapshot; not historical stock",
            )
    return len(receipts)


def run_mrp_demonstration(
    session: Session,
    company_name: str,
    order_run_name: str,
    credit_run_name: str,
    economic_run_name: str,
    as_of: date,
    horizon: date,
    run_prefix: str = "phase3c3-mrp-demo",
    config: MRPConfig | None = None,
) -> dict[str, object]:
    """Compare zero, constrained and higher synthetic stock against one backlog."""
    config = config or load_mrp_config()
    if as_of != date(2026, 3, 31) or horizon < as_of:
        raise ValueError("the reference MRP demonstration requires 31 March 2026 or a later horizon")
    suffixes = ("A", "B", "C", "B-later")
    if any(len(f"{run_prefix}-{suffix}") > 100 for suffix in suffixes):
        raise ValueError("MRP demonstration run prefix is too long")
    names = {suffix: f"{run_prefix}-{suffix}" for suffix in suffixes}
    inventory_keys = {letter: f"{run_prefix}-{letter}-inventory" for letter in ("A", "B", "C")}
    procurement_names = {letter: f"{run_prefix}-{letter}-procurement" for letter in ("A", "B", "C")}
    existing = set(session.scalars(select(MRPRun.name).where(
        MRPRun.name.in_(list(names.values()))
    )))
    session.commit()
    if existing:
        if existing != set(names.values()):
            raise ValueError("partial MRP demonstration exists; use a new run prefix")
        return {
            "run_prefix": run_prefix,
            "matched_inventory_scenarios": compare_mrp_runs(
                session, [names["A"], names["B"], names["C"]]
            ),
            "after_receipts": {
                "report": _summary_by_name(session, names["B-later"]),
                "idempotent_replay": True,
            },
            "idempotent_replay": True,
        }

    start_date = date(2026, 1, 1)
    procurement_config = load_procurement_config()
    seed_supplier_commercial_profiles(session, company_name, procurement_config)
    session.commit()
    for letter in ("A", "B", "C"):
        create_inventory_run(
            session, company_name, inventory_keys[letter], start_date,
            "demonstration", horizon,
        )
        create_procurement_run(
            session, company_name, procurement_names[letter], inventory_keys[letter],
            economic_run_name, "balanced", start_date, horizon, 3502026,
            procurement_config,
        )

    baseline = plan_mrp(
        session, names["A"], order_run_name, credit_run_name, inventory_keys["A"],
        as_of, horizon, procurement_run_name=procurement_names["A"], config=config,
    )
    baseline_id = session.scalar(select(MRPRun.id).where(MRPRun.name == names["A"]))
    baseline_orders = session.scalars(select(MRPOrderLine).where(
        MRPOrderLine.mrp_run_id == baseline_id
    )).all()
    baseline_materials = session.scalars(select(MRPMaterialPlan).where(
        MRPMaterialPlan.mrp_run_id == baseline_id
    )).all()
    session.commit()

    scenario_records = {"A": 0}
    for letter, factor in (("B", D(".35")), ("C", D(".70"))):
        scenario_records[letter] = _seed_factor_stock(
            session, inventory_keys[letter], baseline_orders, baseline_materials,
            factor, start_date, 100000 if letter == "B" else 200000,
        )
        session.commit()
    plans: dict[str, dict[str, object]] = {"A": baseline}
    for letter in ("B", "C"):
        plans[letter] = plan_mrp(
            session, names[letter], order_run_name, credit_run_name,
            inventory_keys[letter], as_of, horizon,
            procurement_run_name=procurement_names[letter], config=config,
        )

    released = release_mrp_requisitions(
        session, names["B"], procurement_names["B"], as_of,
    )
    session.commit()
    receipts: dict[str, object] = {
        "goods_receipts_posted": 0,
        "accepted_inventory_value_gbp": "0.00",
    }
    if released["released_requisitions"]:
        select_suppliers(session, procurement_names["B"], procurement_config)
        generate_purchase_orders(session, procurement_names["B"])
        simulate_deliveries(session, procurement_names["B"], horizon)
        receipts = process_goods_receipts(session, procurement_names["B"], horizon)
    session.commit()
    later = plan_mrp(
        session, names["B-later"], order_run_name, credit_run_name,
        inventory_keys["B"], horizon, horizon,
        procurement_run_name=procurement_names["B"], config=config,
    )
    return {
        "run_prefix": run_prefix,
        "source_order_run": order_run_name,
        "source_credit_run": credit_run_name,
        "as_of": as_of.isoformat(),
        "planning_horizon": horizon.isoformat(),
        "synthetic_stock_assumptions": {
            "A": "0% of calculated finished/resale demand and material requirements",
            "B": "35% of calculated finished/resale demand and material requirements",
            "C": "70% of calculated finished/resale demand and material requirements",
            "snapshot_date": start_date.isoformat(),
            "not_historical_or_verified_stock": True,
        },
        "synthetic_receipt_rows": scenario_records,
        "matched_inventory_scenarios": compare_mrp_runs(
            session, [names["A"], names["B"], names["C"]]
        ),
        "procurement_release": released,
        "procurement_receipts": receipts,
        "after_receipts": {
            "report": later,
            "no_double_counting_convention": (
                "Posted accepted receipts are in the dated inventory snapshot; their delivered quantity "
                "is removed from open PO supply. Only unposted accepted receipts and unreceived PO quantity "
                "remain as incoming supply."
            ),
        },
        "idempotent_replay": False,
    }


def _summary_by_name(session: Session, name: str) -> dict[str, object]:
    from enterprisesim.mrp.service import _summary_for_run

    run = session.scalar(select(MRPRun).where(MRPRun.name == name))
    if run is None:
        raise ValueError(f"MRP run not found: {name}")
    return _summary_for_run(session, run, replay=True)
