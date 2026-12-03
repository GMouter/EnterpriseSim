"""Dated stock, valuation, warehouse, WIP and opening reconciliation reports."""

import csv
from collections import defaultdict
from datetime import date
from pathlib import Path
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.inventory.models import (
    InventoryBalance,
    InventoryItem,
    InventoryLocation,
    InventoryMovement,
    InventoryReservation,
    InventoryReservationEvent,
    InventoryRun,
    InventoryWarehouse,
    WipBatch,
)
from enterprisesim.models import Account, Company, Facility
from enterprisesim.reports import trial_balance
from enterprisesim.seed import OPENING_REFERENCE
from enterprisesim.inventory.service import (
    FINISHED_GOODS_VALUE,
    OPENING_DATE,
    OPENING_RUN_KEY,
    RAW_MATERIALS_VALUE,
    WORK_IN_PROGRESS_VALUE,
)

ZERO = Decimal(0)


def _run(session: Session, run_key: str) -> InventoryRun:
    run = session.scalar(select(InventoryRun).where(InventoryRun.run_key == run_key))
    if run is None:
        raise ValueError(f"inventory run not found: {run_key}")
    return run


def _validate_as_of(run: InventoryRun, as_of: date) -> None:
    if as_of < run.start_date or (run.end_date is not None and as_of > run.end_date):
        raise ValueError("inventory report date is outside the run's dated snapshot")


def _currency(value: Decimal) -> str:
    return f"{value:.2f}"


def _value_allocations(value: Decimal, quantities: dict[int, Decimal]) -> dict[int, Decimal]:
    positive = {key: qty for key, qty in quantities.items() if qty > 0}
    if not positive:
        return {}
    pence = int(value * 100)
    total_quantity = sum(positive.values(), ZERO)
    exact = {key: Decimal(pence) * qty / total_quantity for key, qty in positive.items()}
    portions = {key: int(amount) for key, amount in exact.items()}
    residual = pence - sum(portions.values())
    order = sorted(positive, key=lambda key: (-(exact[key] - portions[key]), key))
    for key in order[:residual]:
        portions[key] += 1
    return {key: Decimal(amount) / Decimal(100) for key, amount in portions.items()}


def inventory_snapshot(session: Session, run_key: str, as_of: date) -> dict[str, object]:
    run = _run(session, run_key)
    _validate_as_of(run, as_of)
    movements = session.scalars(
        select(InventoryMovement)
        .where(InventoryMovement.run_id == run.id, InventoryMovement.effective_date <= as_of)
        .order_by(InventoryMovement.effective_date, InventoryMovement.id)
    ).all()
    pool_quantities: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    pool_values: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    location_quantities: dict[tuple[int, int, int], Decimal] = defaultdict(Decimal)
    for movement in movements:
        key = (movement.item_id, movement.facility_id)
        pool_quantities[key] += movement.quantity_delta
        pool_values[key] += movement.value_delta
        if movement.from_location_id is not None:
            location_quantities[(*key, movement.from_location_id)] -= movement.quantity
        if movement.to_location_id is not None:
            location_quantities[(*key, movement.to_location_id)] += movement.quantity
    reservation_events = session.execute(
        select(InventoryReservationEvent, InventoryReservation)
        .join(InventoryReservation, InventoryReservation.id == InventoryReservationEvent.reservation_id)
        .where(
            InventoryReservationEvent.run_id == run.id,
            InventoryReservationEvent.effective_date <= as_of,
        )
        .order_by(InventoryReservationEvent.effective_date, InventoryReservationEvent.id)
    ).all()
    reserved: dict[tuple[int, int, int], Decimal] = defaultdict(Decimal)
    for event, reservation in reservation_events:
        key = (reservation.item_id, reservation.facility_id, reservation.location_id)
        reserved[key] += event.quantity if event.action == "reserve" else -event.quantity

    item_ids = {item_id for item_id, _ in pool_quantities}
    location_ids = {location_id for _, _, location_id in location_quantities}
    items = {
        row.id: row for row in session.scalars(
            select(InventoryItem).where(InventoryItem.id.in_(item_ids))
        )
    } if item_ids else {}
    locations = {
        row.id: row for row in session.scalars(
            select(InventoryLocation).where(InventoryLocation.id.in_(location_ids))
        )
    } if location_ids else {}
    warehouses = {
        row.id: row for row in session.scalars(select(InventoryWarehouse))
    }
    facilities = {
        row.id: row for row in session.scalars(select(Facility).where(Facility.company_id == run.company_id))
    }
    accounts = {
        row.id: row for row in session.scalars(select(Account).where(Account.company_id == run.company_id))
    }
    location_metadata: dict[int, tuple[InventoryWarehouse, Facility]] = {}
    for location in locations.values():
        warehouse = warehouses[location.warehouse_id]
        location_metadata[location.id] = (warehouse, facilities[warehouse.facility_id])

    rows: list[dict[str, object]] = []
    pool_rows: list[dict[str, object]] = []
    for (item_id, facility_id), quantity in sorted(pool_quantities.items()):
        value = pool_values[(item_id, facility_id)]
        if quantity < 0 or value < 0 or (quantity == 0 and value != 0):
            raise ValueError("dated movement history produces an invalid inventory pool")
        if quantity == 0:
            continue
        item = items[item_id]
        facility = facilities[facility_id]
        account = accounts[item.control_account_id]
        pool_rows.append({
            "item_id": item.id,
            "item_code": item.item_code,
            "category": item.category,
            "unit": item.unit,
            "facility_id": facility.id,
            "facility": facility.name,
            "control_account_code": account.code,
            "quantity": quantity,
            "carrying_value_gbp": value,
            "average_unit_cost_gbp": value / quantity,
        })
        pool_location_quantities = {
            location_id: location_quantities[(item_id, facility_id, location_id)]
            for key_item, key_facility, location_id in location_quantities
            if key_item == item_id and key_facility == facility_id
            and location_quantities[(item_id, facility_id, location_id)] > 0
        }
        location_values = _value_allocations(value, pool_location_quantities)
        for location_id, location_quantity in sorted(pool_location_quantities.items()):
            location = locations[location_id]
            warehouse, location_facility = location_metadata[location_id]
            reservation_key = (item_id, facility_id, location_id)
            reserved_quantity = reserved[reservation_key]
            if reserved_quantity < 0 or reserved_quantity > location_quantity:
                raise ValueError("dated reservations do not reconcile to physical inventory")
            available = ZERO if location.location_type == "quality_quarantine" else location_quantity - reserved_quantity
            rows.append({
                "run_key": run.run_key,
                "as_of": as_of.isoformat(),
                "item_code": item.item_code,
                "category": item.category,
                "unit": item.unit,
                "quantity": location_quantity,
                "facility_id": location_facility.id,
                "facility": location_facility.name,
                "warehouse_code": warehouse.code,
                "location_code": location.code,
                "location_type": location.location_type,
                "stock_condition": "quarantined" if location.location_type == "quality_quarantine" else "serviceable",
                "reserved_quantity": reserved_quantity,
                "available_quantity": available,
                "carrying_value_gbp": location_values[location_id],
                "control_account_code": account.code,
                "average_unit_cost_gbp": value / quantity,
            })
    for key, quantity in location_quantities.items():
        if quantity < 0:
            raise ValueError(f"dated movements produce negative stock at location {key[2]}")
    for key, quantity in reserved.items():
        if quantity < 0:
            raise ValueError("dated reservation history produces a negative reservation")
    return {
        "run_key": run.run_key,
        "run_type": run.run_type,
        "as_of": as_of.isoformat(),
        "pool_count": len(pool_rows),
        "location_count": len(rows),
        "pools": pool_rows,
        "locations": rows,
    }


def inventory_balance_report(session: Session, run_key: str, as_of: date) -> dict[str, object]:
    snapshot = inventory_snapshot(session, run_key, as_of)
    pools = snapshot["pools"]
    locations = snapshot["locations"]
    return {
        "run_key": run_key,
        "as_of": as_of.isoformat(),
        "pool_count": len(pools),
        "quantity_note": "Quantities are reported by item and unit; unlike units are not totalled.",
        "inventory": [
            {
                **row,
                "quantity": str(row["quantity"]),
                "carrying_value_gbp": _currency(row["carrying_value_gbp"]),
                "average_unit_cost_gbp": str(row["average_unit_cost_gbp"]),
            }
            for row in pools
        ],
        "location_balances": [
            {
                **row,
                "quantity": str(row["quantity"]),
                "reserved_quantity": str(row["reserved_quantity"]),
                "available_quantity": str(row["available_quantity"]),
                "carrying_value_gbp": _currency(row["carrying_value_gbp"]),
                "average_unit_cost_gbp": str(row["average_unit_cost_gbp"]),
            }
            for row in locations
        ],
    }


def inventory_location_report(session: Session) -> dict[str, object]:
    warehouses = session.execute(
        select(InventoryWarehouse, Facility)
        .join(Facility, Facility.id == InventoryWarehouse.facility_id)
        .order_by(InventoryWarehouse.code)
    ).all()
    rows: list[dict[str, str]] = []
    for warehouse, facility in warehouses:
        locations = session.scalars(
            select(InventoryLocation)
            .where(InventoryLocation.warehouse_id == warehouse.id)
            .order_by(InventoryLocation.code)
        ).all()
        for location in locations:
            rows.append({
                "facility": facility.name,
                "warehouse_code": warehouse.code,
                "warehouse_name": warehouse.name,
                "location_code": location.code,
                "location_name": location.name,
                "location_type": location.location_type,
            })
    return {"warehouse_count": len(warehouses), "location_count": len(rows), "locations": rows}


def inventory_valuation_report(session: Session, run_key: str, as_of: date) -> dict[str, object]:
    snapshot = inventory_snapshot(session, run_key, as_of)
    by_account: dict[str, Decimal] = defaultdict(Decimal)
    by_facility: dict[str, Decimal] = defaultdict(Decimal)
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    by_item: dict[str, Decimal] = defaultdict(Decimal)
    for pool in snapshot["pools"]:
        amount = pool["carrying_value_gbp"]
        by_account[pool["control_account_code"]] += amount
        by_facility[pool["facility"]] += amount
        by_category[pool["category"]] += amount
        by_item[pool["item_code"]] += amount
    return {
        "run_key": run_key,
        "as_of": as_of.isoformat(),
        "by_control_account_gbp": {key: _currency(value) for key, value in sorted(by_account.items())},
        "by_facility_gbp": {key: _currency(value) for key, value in sorted(by_facility.items())},
        "by_category_gbp": {key: _currency(value) for key, value in sorted(by_category.items())},
        "by_item_gbp": {key: _currency(value) for key, value in sorted(by_item.items())},
        "total_carrying_value_gbp": _currency(sum(by_account.values(), ZERO)),
    }


def inventory_wip_report(session: Session, run_key: str, as_of: date) -> dict[str, object]:
    run = _run(session, run_key)
    _validate_as_of(run, as_of)
    batches = session.scalars(
        select(WipBatch)
        .where(WipBatch.run_id == run.id, WipBatch.production_date <= as_of)
        .order_by(WipBatch.facility_id, WipBatch.batch_code)
    ).all()
    rows = []
    by_stage: dict[str, Decimal] = defaultdict(Decimal)
    for batch in batches:
        item = session.get(InventoryItem, batch.item_id)
        rows.append({
            "batch_code": batch.batch_code,
            "item_code": item.item_code,
            "facility_id": batch.facility_id,
            "planned_quantity": str(batch.planned_quantity),
            "unit": item.unit,
            "current_stage": batch.current_stage,
            "material_cost_gbp": _currency(batch.material_cost),
            "labour_cost_gbp": _currency(batch.labour_cost),
            "other_conversion_cost_gbp": _currency(batch.other_conversion_cost),
            "unallocated_legacy_cost_gbp": _currency(batch.unallocated_legacy_cost),
            "carrying_value_gbp": _currency(batch.carrying_value),
            "production_date": batch.production_date.isoformat(),
            "provenance": batch.provenance,
        })
        by_stage[batch.current_stage] += batch.carrying_value
    return {
        "run_key": run_key,
        "as_of": as_of.isoformat(),
        "batch_count": len(rows),
        "by_stage_gbp": {key: _currency(value) for key, value in sorted(by_stage.items())},
        "batches": rows,
    }


def reconcile_opening_inventory(session: Session, company_name: str) -> dict[str, object]:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    run = session.scalar(select(InventoryRun).where(
        InventoryRun.company_id == company.id, InventoryRun.run_key == OPENING_RUN_KEY))
    if run is None:
        return {
            "as_of": OPENING_DATE.isoformat(), "run_key": OPENING_RUN_KEY,
            "reconciled": False, "reason": "opening inventory has not been seeded",
        }
    snapshot = inventory_snapshot(session, OPENING_RUN_KEY, OPENING_DATE)
    actual = {code: Decimal(value) for code, value in inventory_valuation_report(
        session, OPENING_RUN_KEY, OPENING_DATE)["by_control_account_gbp"].items()}
    gl_rows = trial_balance(session, company.id, as_of=OPENING_DATE, reference=OPENING_REFERENCE)
    gl = {
        row.code: row.debit - row.credit
        for row in gl_rows if row.code in {"1200", "1210", "1220"}
    }
    detail = {
        "1200": actual.get("1200", ZERO),
        "1210": actual.get("1210", ZERO),
        "1220": actual.get("1220", ZERO),
    }
    differences = {code: gl.get(code, ZERO) - detail[code] for code in detail}
    wip = inventory_wip_report(session, OPENING_RUN_KEY, OPENING_DATE)
    adjustment_rows = session.execute(
        select(Account.code, InventoryMovement.valuation_adjustment_gbp)
        .join(InventoryItem, InventoryItem.control_account_id == Account.id)
        .join(InventoryMovement, InventoryMovement.item_id == InventoryItem.id)
        .where(
            InventoryMovement.run_id == run.id,
            InventoryMovement.movement_type == "opening",
        )
    ).all()
    adjustments: dict[str, Decimal] = defaultdict(Decimal)
    for code, amount in adjustment_rows:
        adjustments[code] += amount
    expected = {
        "1200": RAW_MATERIALS_VALUE,
        "1210": WORK_IN_PROGRESS_VALUE,
        "1220": FINISHED_GOODS_VALUE,
    }
    reconciled = all(
        detail[code] == gl.get(code, ZERO) == expected[code] for code in expected
    )
    return {
        "as_of": OPENING_DATE.isoformat(),
        "run_key": OPENING_RUN_KEY,
        "reconciled": reconciled,
        "opening_accounts_gbp": {code: _currency(gl.get(code, ZERO)) for code in expected},
        "subledger_by_control_account_gbp": {code: _currency(detail[code]) for code in detail},
        "difference_gbp": {code: _currency(differences[code]) for code in differences},
        "opening_valuation_adjustment_gbp": {
            code: _currency(adjustments[code]) for code in sorted(expected)
        },
        "total_gbp": _currency(sum(detail.values(), ZERO)),
        "movement_count": len(session.scalars(select(InventoryMovement).where(
            InventoryMovement.run_id == run.id)).all()),
        "pool_count": snapshot["pool_count"],
        "warehouse_location_count": inventory_location_report(session)["location_count"],
        "wip_batch_count": wip["batch_count"],
        "wip_by_stage_gbp": wip["by_stage_gbp"],
    }


def export_inventory(session: Session, run_key: str, as_of: date, path: str | Path) -> int:
    rows = inventory_snapshot(session, run_key, as_of)["locations"]
    columns = (
        "run_key", "as_of", "item_code", "category", "unit", "quantity",
        "facility_id", "facility", "warehouse_code", "location_code", "location_type",
        "stock_condition", "reserved_quantity", "available_quantity",
        "carrying_value_gbp", "control_account_code", "average_unit_cost_gbp",
    )
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                **row,
                "quantity": str(row["quantity"]),
                "reserved_quantity": str(row["reserved_quantity"]),
                "available_quantity": str(row["available_quantity"]),
                "carrying_value_gbp": _currency(row["carrying_value_gbp"]),
                "average_unit_cost_gbp": str(row["average_unit_cost_gbp"]),
            })
    return len(rows)
