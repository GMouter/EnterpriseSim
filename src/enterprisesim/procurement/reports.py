"""As-of procurement, supplier performance and comparison reports."""

import csv
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.economics.models import EconomicRun
from enterprisesim.inventory.models import InventoryItem, InventoryRun
from enterprisesim.manufacturing.models import Material, SupplierProfile
from enterprisesim.models import Company, Facility, Supplier
from enterprisesim.procurement.models import (
    GoodsReceipt,
    InventoryReceiptPosting,
    ProcurementRun,
    PurchaseOrder,
    PurchaseOrderEvent,
    PurchaseOrderLine,
    PurchaseOrderLineEvent,
    PurchaseRequisition,
    SupplierCommercialProfile,
    SupplierSelection,
)

D = Decimal
ZERO = D(0)
CENT = D(".01")


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _run(session: Session, name: str) -> ProcurementRun:
    run = session.scalar(select(ProcurementRun).where(ProcurementRun.name == name))
    if run is None:
        raise ValueError(f"procurement run not found: {name}")
    return run


def _validate_as_of(run: ProcurementRun, as_of: date) -> None:
    if as_of < run.start_date or run.end_date is not None and as_of > run.end_date:
        raise ValueError("procurement as-of date is outside the run")


def supplier_profile_report(session: Session, company_name: str) -> dict[str, object]:
    company_id = session.scalar(select(Company.id).where(Company.name == company_name))
    if company_id is None:
        raise ValueError(f"company not found: {company_name}")
    suppliers = session.execute(
        select(Supplier, SupplierProfile)
        .join(SupplierProfile, SupplierProfile.supplier_id == Supplier.id)
        .order_by(SupplierProfile.code)
    ).all()
    company_suppliers = [(supplier, profile) for supplier, profile in suppliers
                         if supplier.company_id == company_id]
    profile_rows = session.scalars(select(SupplierCommercialProfile).order_by(
        SupplierCommercialProfile.supplier_id, SupplierCommercialProfile.material_id,
        SupplierCommercialProfile.version,
    )).all()
    material_profiles = [row for row in profile_rows if row.material_id is not None]
    service_profiles = [row for row in profile_rows if row.service_code is not None]
    supplier_by_id = {supplier.id: (supplier, master) for supplier, master in company_suppliers}
    materials = {row.id: row for row in session.scalars(select(Material))}
    return {
        "company": company_name,
        "supplier_count": len(company_suppliers),
        "material_profile_count": sum(row.supplier_id in supplier_by_id for row in material_profiles),
        "outsourced_processing_profile_count": sum(
            row.supplier_id in supplier_by_id for row in service_profiles
        ),
        "profiles": [
            {
                "supplier_code": supplier_by_id[row.supplier_id][1].code,
                "supplier": supplier_by_id[row.supplier_id][0].name,
                "material_code": materials[row.material_id].code,
                "material_category": materials[row.material_id].category,
                "unit": materials[row.material_id].unit,
                "version": row.version,
                "effective_from": row.effective_from.isoformat(),
                "effective_to": None if row.effective_to is None else row.effective_to.isoformat(),
                "reference_price_gbp": _money(row.reference_price_gbp),
                "transaction_currency": row.transaction_currency,
                "minimum_quantity": str(row.minimum_quantity),
                "quantity_increment": str(row.quantity_increment),
                "capacity_quantity_per_period": str(row.capacity_quantity),
                "capacity_period_days": row.capacity_period_days,
                "lead_days": row.lead_days,
                "lead_variability_days": row.lead_variability_days,
                "delivery_reliability": str(row.delivery_reliability),
                "quality_acceptance": str(row.quality_acceptance),
                "payment_days": row.payment_days,
                "geographic_exposure": row.geographic_exposure,
                "risk_classification": row.risk_classification,
            }
            for row in material_profiles if row.supplier_id in supplier_by_id
        ],
        "outsourced_processing_profiles": [
            {
                "supplier_code": supplier_by_id[row.supplier_id][1].code,
                "supplier": supplier_by_id[row.supplier_id][0].name,
                "service_code": row.service_code,
                "version": row.version,
                "effective_from": row.effective_from.isoformat(),
                "transaction_currency": row.transaction_currency,
                "reference_price_gbp": _money(row.reference_price_gbp),
                "capacity_quantity_per_period": str(row.capacity_quantity),
                "capacity_period_days": row.capacity_period_days,
                "lead_days": row.lead_days,
                "quality_acceptance": str(row.quality_acceptance),
                "risk_classification": row.risk_classification,
                "physical_inventory": False,
            }
            for row in service_profiles if row.supplier_id in supplier_by_id
        ],
    }


def procurement_snapshot(session: Session, run_name: str, as_of: date) -> dict[str, object]:
    run = _run(session, run_name)
    _validate_as_of(run, as_of)
    requisitions = session.scalars(select(PurchaseRequisition).where(
        PurchaseRequisition.run_id == run.id,
        PurchaseRequisition.request_date <= as_of,
    ).order_by(PurchaseRequisition.request_date, PurchaseRequisition.reference)).all()
    selections = session.scalars(select(SupplierSelection).where(
        SupplierSelection.run_id == run.id,
        SupplierSelection.requisition_id.in_(
            select(PurchaseRequisition.id).where(
                PurchaseRequisition.run_id == run.id,
                PurchaseRequisition.request_date <= as_of,
            )
        ),
    )).all()
    orders = session.scalars(select(PurchaseOrder).where(
        PurchaseOrder.run_id == run.id,
        PurchaseOrder.order_date <= as_of,
    ).order_by(PurchaseOrder.order_date, PurchaseOrder.reference)).all()
    lines = session.scalars(select(PurchaseOrderLine).where(
        PurchaseOrderLine.run_id == run.id,
        PurchaseOrderLine.order_date <= as_of,
    ).order_by(PurchaseOrderLine.order_date, PurchaseOrderLine.reference)).all()
    line_ids = {line.id for line in lines}
    receipts = session.scalars(select(GoodsReceipt).where(
        GoodsReceipt.run_id == run.id,
        GoodsReceipt.actual_date <= as_of,
        GoodsReceipt.simulated_at <= as_of,
        GoodsReceipt.line_id.in_(line_ids),
    ).order_by(GoodsReceipt.actual_date, GoodsReceipt.id)).all() if lines else []
    receipt_by_line: dict[int, list[GoodsReceipt]] = defaultdict(list)
    for receipt in receipts:
        receipt_by_line[receipt.line_id].append(receipt)
    cancellations = session.scalars(select(PurchaseOrderLineEvent).where(
        PurchaseOrderLineEvent.run_id == run.id,
        PurchaseOrderLineEvent.event_date <= as_of,
    )).all()
    cancelled_by_line: dict[int, Decimal] = defaultdict(Decimal)
    for event in cancellations:
        cancelled_by_line[event.line_id] += event.quantity
    posted_receipts = session.execute(
        select(InventoryReceiptPosting, GoodsReceipt)
        .join(GoodsReceipt, GoodsReceipt.id == InventoryReceiptPosting.goods_receipt_id)
        .where(
            GoodsReceipt.run_id == run.id,
            GoodsReceipt.actual_date <= as_of,
            GoodsReceipt.simulated_at <= as_of,
            InventoryReceiptPosting.posted_date <= as_of,
        )
    ).all()
    posting_by_receipt = {receipt.id: posting for posting, receipt in posted_receipts}
    suppliers = {row.id: row for row in session.scalars(select(Supplier))}
    supplier_profiles = {row.supplier_id: row for row in session.scalars(select(SupplierProfile))}
    items = {row.id: row for row in session.scalars(select(InventoryItem))}
    materials = {row.id: row for row in session.scalars(select(Material))}
    facilities = {row.id: row for row in session.scalars(select(Facility))}
    line_rows = []
    currency_commitments: dict[str, Decimal] = defaultdict(Decimal)
    outstanding_by_currency: dict[str, Decimal] = defaultdict(Decimal)
    commitments_by_supplier: dict[str, Decimal] = defaultdict(Decimal)
    outstanding_by_supplier: dict[str, Decimal] = defaultdict(Decimal)
    quantity_rows: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"ordered": ZERO, "delivered": ZERO, "accepted": ZERO, "quarantined": ZERO,
                 "rejected": ZERO, "outstanding": ZERO, "unfulfilled_requisition": ZERO}
    )
    on_time = 0
    late = 0
    actual_lead_days = []
    purchase_price_variance = ZERO
    actual_receipt_gbp = ZERO
    actual_landed_gbp = ZERO
    expected_receipts = ZERO
    for line in lines:
        order = next(row for row in orders if row.id == line.order_id)
        supplier = suppliers[order.supplier_id]
        supplier_code = supplier_profiles[order.supplier_id].code
        item = items[line.inventory_item_id]
        material = materials[item.material_id]
        received_rows = receipt_by_line.get(line.id, [])
        delivered = sum((row.delivered_quantity for row in received_rows), ZERO)
        accepted = sum((row.accepted_quantity for row in received_rows), ZERO)
        quarantined = sum((row.quarantined_quantity for row in received_rows), ZERO)
        rejected = sum((row.rejected_quantity for row in received_rows), ZERO)
        cancelled = cancelled_by_line[line.id]
        outstanding = line.ordered_quantity - delivered - cancelled
        if outstanding < 0:
            raise ValueError(f"purchase order line quantities do not reconcile: {line.reference}")
        transaction_outstanding = (line.unit_transaction_price * outstanding).quantize(CENT)
        gbp_outstanding = (line.unit_gbp_equivalent * outstanding).quantize(CENT)
        currency_commitments[order.currency_code] += line.transaction_value
        outstanding_by_currency[order.currency_code] += transaction_outstanding
        commitments_by_supplier[supplier_code] += line.order_date_gbp_value
        outstanding_by_supplier[supplier_code] += gbp_outstanding
        expected_receipts += gbp_outstanding if line.expected_date <= as_of else ZERO
        variance_per_unit = line.unit_gbp_equivalent - session.get(
            SupplierCommercialProfile, line.profile_id
        ).reference_price_gbp
        purchase_price_variance += variance_per_unit * line.ordered_quantity
        for receipt in received_rows:
            if receipt.actual_date <= receipt.expected_date:
                on_time += 1
            else:
                late += 1
            actual_lead_days.append((receipt.actual_date - line.order_date).days)
            actual_receipt_gbp += receipt.receipt_value_gbp
            posting = posting_by_receipt.get(receipt.id)
            if posting is not None:
                actual_landed_gbp += posting.carrying_value_gbp
        group = quantity_rows[(material.code, line.unit)]
        group["ordered"] += line.ordered_quantity
        group["delivered"] += delivered
        group["accepted"] += accepted
        group["quarantined"] += quarantined
        group["rejected"] += rejected
        group["outstanding"] += outstanding
        line_receipt_postings = [
            posting_by_receipt[receipt.id] for receipt in received_rows if receipt.id in posting_by_receipt
        ]
        line_status = "submitted"
        if delivered:
            line_status = "fully_received" if outstanding == 0 else "partially_received"
        if outstanding == 0 and cancelled:
            line_status = "cancelled"
        line_rows.append({
            "purchase_order": order.reference,
            "line_id": line.id,
            "line_reference": line.reference,
            "requisition": session.get(PurchaseRequisition, line.requisition_id).reference,
            "supplier_code": supplier_code,
            "supplier": supplier.name,
            "facility": facilities[order.facility_id].name,
            "material_code": material.code,
            "material_category": material.category,
            "unit": line.unit,
            "currency": order.currency_code,
            "order_date": line.order_date.isoformat(),
            "required_date": line.required_date.isoformat(),
            "expected_date": line.expected_date.isoformat(),
            "status": line_status,
            "ordered_quantity": str(line.ordered_quantity),
            "cancelled_quantity": str(cancelled),
            "delivered_quantity": str(delivered),
            "accepted_quantity": str(accepted),
            "quarantined_quantity": str(quarantined),
            "rejected_quantity": str(rejected),
            "outstanding_quantity": str(outstanding),
            "transaction_value": _money(line.transaction_value),
            "outstanding_transaction_value": _money(transaction_outstanding),
            "order_date_gbp_value": _money(line.order_date_gbp_value),
            "outstanding_gbp_value": _money(gbp_outstanding),
            "freight_gbp": _money(line.freight_gbp),
            "order_date_fx_quote_per_gbp": str(line.fx_rate),
            "receipt_count": len(received_rows),
            "inventory_posted_receipt_count": len(line_receipt_postings),
        })
    requisition_covered: dict[int, Decimal] = defaultdict(Decimal)
    requisition_selected: dict[int, Decimal] = defaultdict(Decimal)
    for selection in selections:
        requisition_selected[selection.requisition_id] += selection.allocation_quantity
        if selection.status in {"allocated", "overridden"}:
            requisition_covered[selection.requisition_id] += selection.allocation_quantity
    unfulfilled_by_material: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    requisition_rows = []
    for req in requisitions:
        item = items[req.inventory_item_id]
        material = materials[item.material_id]
        selected = requisition_covered[req.id]
        if requisition_selected[req.id] and requisition_selected[req.id] != req.quantity:
            raise ValueError(f"supplier selection does not reconcile to {req.reference}")
        unfulfilled = req.quantity - selected if selections else req.quantity
        if unfulfilled < 0:
            raise ValueError(f"supplier allocations exceed requisition {req.reference}")
        unfulfilled_by_material[(material.code, req.unit)] += unfulfilled
        quantity_rows[(material.code, req.unit)]["unfulfilled_requisition"] += unfulfilled
        requisition_rows.append({
            "reference": req.reference,
            "request_date": req.request_date.isoformat(),
            "required_date": req.required_date.isoformat(),
            "facility": facilities[req.facility_id].name,
            "material_code": material.code,
            "material_category": material.category,
            "quantity": str(req.quantity),
            "unit": req.unit,
            "allocated_quantity": str(selected),
            "unfulfilled_quantity": str(unfulfilled),
            "priority": req.priority,
        })
    currency_commitments = {key: value for key, value in currency_commitments.items()}
    total_commitment_gbp = sum((row.order_date_gbp_value for row in lines), ZERO)
    total_outstanding_gbp = sum(
        (D(row["outstanding_gbp_value"]) for row in line_rows), ZERO
    )
    supplier_total = sum(commitments_by_supplier.values(), ZERO)
    concentration = {
        code: {
            "commitment_gbp": _money(amount),
            "share": str(ZERO if supplier_total == 0 else amount / supplier_total),
            "outstanding_gbp": _money(outstanding_by_supplier[code]),
        }
        for code, amount in sorted(commitments_by_supplier.items())
    }
    source_count_by_material: dict[str, set[int]] = defaultdict(set)
    for selection in selections:
        if selection.supplier_id is not None and selection.profile_id is not None:
            profile = session.get(SupplierCommercialProfile, selection.profile_id)
            source_count_by_material[materials[items[
                session.get(PurchaseRequisition, selection.requisition_id).inventory_item_id
            ].material_id].code].add(profile.supplier_id)
    inventory = session.get(InventoryRun, run.inventory_run_id)
    from enterprisesim.inventory.reports import inventory_snapshot
    stock = inventory_snapshot(session, inventory.run_key, as_of)
    inventory_total = sum((row["carrying_value_gbp"] for row in stock["pools"]), ZERO)
    posted_receipt_count = len(posted_receipts)
    return {
        "run": run.name,
        "strategy": run.strategy,
        "as_of": as_of.isoformat(),
        "economic_run": session.get(EconomicRun, run.economic_run_id).name,
        "requisition_count": len(requisitions),
        "requisition_quantity_by_material_unit": [
            {
                "material_code": code, "unit": unit,
                **{key: str(value) for key, value in values.items()},
            }
            for (code, unit), values in sorted(quantity_rows.items())
        ],
        "requisitions": requisition_rows,
        "purchase_order_count": len(orders),
        "purchase_order_line_count": len(lines),
        "purchase_commitment_gbp": _money(total_commitment_gbp),
        "outstanding_purchase_commitment_gbp": _money(total_outstanding_gbp),
        "expected_receipts_due_by_as_of_gbp": _money(expected_receipts),
        "transaction_commitments_by_currency": {
            currency: _money(amount) for currency, amount in sorted(currency_commitments.items())
        },
        "outstanding_transaction_commitments_by_currency": {
            currency: _money(amount) for currency, amount in sorted(outstanding_by_currency.items())
        },
        "purchase_price_variance_vs_supplier_reference_gbp": _money(purchase_price_variance),
        "delivered_quantity": str(sum((row.delivered_quantity for row in receipts), ZERO)),
        "accepted_quantity": str(sum((row.accepted_quantity for row in receipts), ZERO)),
        "quarantined_quantity": str(sum((row.quarantined_quantity for row in receipts), ZERO)),
        "rejected_quantity": str(sum((row.rejected_quantity for row in receipts), ZERO)),
        "actual_receipt_merchandise_value_gbp": _money(actual_receipt_gbp),
        "landed_inventory_receipt_cost_gbp": _money(actual_landed_gbp),
        "inventory_receipt_posting_count": posted_receipt_count,
        "inventory_carrying_value_gbp": _money(inventory_total),
        "delivery_performance": {
            "on_time_deliveries": on_time,
            "late_deliveries": late,
            "on_time_rate": str(ZERO if on_time + late == 0 else D(on_time) / D(on_time + late)),
            "average_lead_days": str(
                ZERO if not actual_lead_days else D(sum(actual_lead_days)) / D(len(actual_lead_days))
            ),
        },
        "supplier_concentration": concentration,
        "single_source_material_count": sum(len(values) == 1 for values in source_count_by_material.values()),
        "unfulfilled_requisition_quantity_by_material_unit": [
            {"material_code": code, "unit": unit, "quantity": str(value)}
            for (code, unit), value in sorted(unfulfilled_by_material.items()) if value
        ],
        "orders": line_rows,
        "future_receipt_outcomes_excluded": True,
    }


def supplier_performance_report(
    session: Session, run_name: str, as_of: date,
) -> dict[str, object]:
    snapshot = procurement_snapshot(session, run_name, as_of)
    values: dict[str, dict[str, object]] = {}
    for row in snapshot["orders"]:
        supplier = row["supplier_code"]
        record = values.setdefault(supplier, {
            "supplier_code": supplier, "supplier": row["supplier"], "orders": 0, "delivered": ZERO,
            "accepted": ZERO, "quarantined": ZERO, "rejected": ZERO, "on_time": 0, "late": 0,
            "lead_days": [],
        })
        record["orders"] += 1
        record["delivered"] += D(row["delivered_quantity"])
        record["accepted"] += D(row["accepted_quantity"])
        record["quarantined"] += D(row["quarantined_quantity"])
        record["rejected"] += D(row["rejected_quantity"])
        line_id = row["line_id"]
        expected = date.fromisoformat(row["expected_date"])
        for receipt in session.scalars(select(GoodsReceipt).where(
            GoodsReceipt.line_id == line_id,
            GoodsReceipt.actual_date <= as_of,
            GoodsReceipt.simulated_at <= as_of,
        )):
            record["lead_days"].append((receipt.actual_date - date.fromisoformat(row["order_date"])).days)
            if receipt.actual_date <= expected:
                record["on_time"] += 1
            else:
                record["late"] += 1
    return {
        "run": run_name,
        "as_of": as_of.isoformat(),
        "suppliers": [
            {
                **{key: value for key, value in row.items() if key != "lead_days"},
                "delivered_quantity": str(row["delivered"]),
                "accepted_quantity": str(row["accepted"]),
                "quarantined_quantity": str(row["quarantined"]),
                "rejected_quantity": str(row["rejected"]),
                "average_actual_lead_days": str(
                    ZERO if not row["lead_days"] else
                    D(sum(row["lead_days"])) / D(len(row["lead_days"]))
                ),
                "on_time_rate": str(
                    ZERO if row["on_time"] + row["late"] == 0 else
                    D(row["on_time"]) / D(row["on_time"] + row["late"])
                ),
            }
            for _, row in sorted(values.items())
        ],
    }


def compare_procurement_strategies(
    session: Session, run_names: list[str], as_of: date,
) -> dict[str, object]:
    if not run_names:
        raise ValueError("at least one procurement run is required for comparison")
    snapshots = [procurement_snapshot(session, name, as_of) for name in run_names]
    fingerprints = {
        (snapshot["economic_run"], snapshot["requisition_count"],
         json.dumps(snapshot["requisitions"], sort_keys=True))
        for snapshot in snapshots
    }
    if len(fingerprints) != 1:
        raise ValueError("procurement strategy runs do not share the same economic path and requisitions")
    return {
        "as_of": as_of.isoformat(),
        "matched_requisition_population": True,
        "strategies": [
            {
                "run": row["run"], "strategy": row["strategy"],
                "requisition_count": row["requisition_count"],
                "purchase_commitment_gbp": row["purchase_commitment_gbp"],
                "outstanding_purchase_commitment_gbp": row["outstanding_purchase_commitment_gbp"],
                "landed_inventory_receipt_cost_gbp": row["landed_inventory_receipt_cost_gbp"],
                "accepted_quantity": row["accepted_quantity"],
                "quarantined_quantity": row["quarantined_quantity"],
                "rejected_quantity": row["rejected_quantity"],
                "unfulfilled_requisition_quantity_by_material_unit":
                    row["unfulfilled_requisition_quantity_by_material_unit"],
                "supplier_concentration": row["supplier_concentration"],
                "delivery_performance": row["delivery_performance"],
                "inventory_carrying_value_gbp": row["inventory_carrying_value_gbp"],
            }
            for row in snapshots
        ],
    }


def export_procurement(
    session: Session, run_name: str, as_of: date, path: str | Path,
) -> int:
    rows = procurement_snapshot(session, run_name, as_of)["orders"]
    fields = (
        "purchase_order", "line_reference", "requisition", "supplier_code", "supplier", "facility",
        "material_code", "material_category", "unit", "currency", "order_date", "required_date",
        "expected_date", "status", "ordered_quantity", "cancelled_quantity", "delivered_quantity",
        "accepted_quantity", "quarantined_quantity", "rejected_quantity", "outstanding_quantity",
        "transaction_value", "outstanding_transaction_value", "order_date_gbp_value",
        "outstanding_gbp_value", "freight_gbp", "order_date_fx_quote_per_gbp", "receipt_count",
        "inventory_posted_receipt_count",
    )
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)
