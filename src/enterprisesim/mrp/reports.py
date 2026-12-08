"""Reconciled MRP summaries, comparisons and CSV exports."""

import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.models import ProductProfile
from enterprisesim.models import Customer, Facility
from enterprisesim.mrp.models import (
    MRPOrderLine,
    MRPOperationPlan,
    MRPMaterialPlan,
    MRPProductionPlan,
    MRPRelease,
    MRPResalePlan,
    MRPRun,
    MRPServicePlan,
)
from enterprisesim.mrp.service import _summary_for_run


def _run(session: Session, name: str) -> MRPRun:
    run = session.scalar(select(MRPRun).where(MRPRun.name == name))
    if run is None:
        raise ValueError(f"MRP run not found: {name}")
    return run


def mrp_report(session: Session, name: str) -> dict[str, object]:
    run = _run(session, name)
    summary = _summary_for_run(session, run)
    order_lines = session.scalars(
        select(MRPOrderLine).where(MRPOrderLine.mrp_run_id == run.id)
        .order_by(MRPOrderLine.need_date, MRPOrderLine.order_id, MRPOrderLine.order_line_id)
    ).all()
    materials = session.scalars(
        select(MRPMaterialPlan).where(MRPMaterialPlan.mrp_run_id == run.id)
        .order_by(MRPMaterialPlan.need_week, MRPMaterialPlan.inventory_item_id,
                  MRPMaterialPlan.facility_id)
    ).all()
    production = session.scalars(
        select(MRPProductionPlan).where(MRPProductionPlan.mrp_run_id == run.id)
        .order_by(MRPProductionPlan.need_week, MRPProductionPlan.product_id,
                  MRPProductionPlan.facility_id)
    ).all()
    service_rows = session.scalars(select(MRPServicePlan).where(
        MRPServicePlan.mrp_run_id == run.id
    ).order_by(MRPServicePlan.need_week, MRPServicePlan.product_id)).all()
    resale_rows = session.scalars(select(MRPResalePlan).where(
        MRPResalePlan.mrp_run_id == run.id
    ).order_by(MRPResalePlan.need_week, MRPResalePlan.product_id)).all()
    releases = session.scalars(select(MRPRelease).where(
        MRPRelease.mrp_run_id == run.id
    ).order_by(MRPRelease.release_date, MRPRelease.id)).all()

    customer_names = {
        row.id: row.name for row in session.scalars(select(Customer).where(
            Customer.id.in_({line.customer_id for line in order_lines})
        ))
    } if order_lines else {}
    product_names = {
        row.product_id: row.sku for row in session.scalars(select(ProductProfile).where(
            ProductProfile.product_id.in_({line.product_id for line in order_lines})
        ))
    } if order_lines else {}
    facilities = {
        row.id: row.name for row in session.scalars(select(Facility).where(
            Facility.id.in_({line.facility_id for line in order_lines if line.facility_id is not None})
            | Facility.id.in_({row.facility_id for row in materials})
            | Facility.id.in_({row.facility_id for row in production})
        ))
    } if order_lines or materials or production else {}
    reasons: dict[str, int] = defaultdict(int)
    for line in order_lines:
        for reason in json.loads(line.reason_codes_json):
            reasons[reason] += 1
    customer_totals: dict[int, Decimal] = defaultdict(Decimal)
    for line in order_lines:
        if line.credit_status == "approved":
            customer_totals[line.customer_id] += line.commitment_gbp
    denominator = sum(customer_totals.values())
    return {
        **summary,
        "order_lines": [{
            "order_id": row.order_id, "order_line_id": row.order_line_id,
            "customer": customer_names.get(row.customer_id), "product": product_names.get(row.product_id),
            "facility": facilities.get(row.facility_id), "need_date": row.need_date.isoformat(),
            "credit_status": row.credit_status, "planning_eligibility": row.eligibility,
            "reason_codes": json.loads(row.reason_codes_json),
            "outstanding_quantity": str(row.outstanding_quantity),
            "finished_goods_quantity": str(row.finished_goods_quantity),
            "net_production_quantity": str(row.net_production_quantity),
            "commitment_gbp": f"{row.commitment_gbp:.2f}",
            "supported_standard_cost_gbp": (
                None if row.supported_standard_cost_gbp is None
                else f"{row.supported_standard_cost_gbp:.2f}"
            ),
            "indicative_standard_cost_surplus_gbp": (
                None if row.indicative_standard_cost_surplus_gbp is None
                else f"{row.indicative_standard_cost_surplus_gbp:.2f}"
            ),
            "existing_inventory_carrying_value_gbp": (
                None if row.existing_inventory_carrying_value_gbp is None
                else f"{row.existing_inventory_carrying_value_gbp:.2f}"
            ),
            "incremental_planned_standard_cost_gbp": (
                None if row.incremental_planned_standard_cost_gbp is None
                else f"{row.incremental_planned_standard_cost_gbp:.2f}"
            ),
            "unsupported_cost_exposure_gbp": (
                None if row.unsupported_cost_exposure_gbp is None
                else f"{row.unsupported_cost_exposure_gbp:.2f}"
            ),
        } for row in order_lines],
        "production_plans": [{
            "product_id": row.product_id, "facility": facilities.get(row.facility_id),
            "need_week": row.need_week.isoformat(),
            "production_start_date": row.production_start_date.isoformat(),
            "required_finished_quantity": str(row.required_finished_quantity),
            "planned_start_quantity": str(row.planned_start_quantity),
            "planned_output_quantity": str(row.planned_output_quantity),
            "batch_surplus_quantity": str(row.batch_surplus_quantity),
            "route_yield": str(row.route_yield), "lead_days": row.lead_days,
            "machine_hours": str(row.machine_hours), "labour_hours": str(row.labour_hours),
        } for row in production],
        "operation_plans": [{
            "production_plan_id": row.production_plan_id,
            "operation_code": row.operation_code, "work_centre_id": row.work_centre_id,
            "machine_hours": str(row.machine_hours), "labour_hours": str(row.labour_hours),
            "outsourced": row.outsourced,
        } for row in session.scalars(select(MRPOperationPlan).where(
            MRPOperationPlan.mrp_run_id == run.id
        ).order_by(MRPOperationPlan.production_plan_id, MRPOperationPlan.id))],
        "material_plans": [{
            "inventory_item_id": row.inventory_item_id, "material_id": row.material_id,
            "facility": facilities.get(row.facility_id), "need_week": row.need_week.isoformat(),
            "need_date": row.need_date.isoformat(), "planned_release_date": row.planned_release_date.isoformat(),
            "unit": row.unit, "gross_requirement": str(row.gross_requirement),
            "available_before": str(row.available_before), "incoming_quantity": str(row.incoming_quantity),
            "safety_stock_target": str(row.safety_stock_target),
            "projected_shortage": str(row.projected_shortage),
            "proposed_quantity": str(row.proposed_quantity), "lot_size_excess": str(row.lot_size_excess),
            "lead_days": row.lead_days, "priority": row.priority,
            "reason_codes": json.loads(row.reason_codes_json),
        } for row in materials],
        "service_plans": [{
            "product_id": row.product_id, "facility": facilities.get(row.facility_id),
            "operation_code": row.operation_code, "need_week": row.need_week.isoformat(),
            "required_units": str(row.required_units),
        } for row in service_rows],
        "resale_plans": [{
            "product_id": row.product_id, "facility": facilities.get(row.facility_id),
            "need_week": row.need_week.isoformat(), "gross_requirement": str(row.gross_requirement),
            "available_quantity": str(row.available_quantity),
            "shortage_quantity": str(row.shortage_quantity), "reason": row.reason,
        } for row in resale_rows],
        "releases": [{
            "mrp_material_plan_id": row.mrp_material_plan_id,
            "requisition_id": row.requisition_id, "release_date": row.release_date.isoformat(),
            "released_quantity": str(row.released_quantity), "reason": row.reason,
        } for row in releases],
        "decision_reason_distribution": dict(sorted(reasons.items())),
        "customer_concentration": [{
            "customer": customer_names.get(customer_id),
            "approved_backlog_gbp": f"{amount:.2f}",
            "share_percent": f"{amount / denominator * 100:.2f}" if denominator else "0.00",
        } for customer_id, amount in sorted(customer_totals.items(), key=lambda item: (-item[1], item[0]))],
    }


def compare_mrp_runs(session: Session, names: list[str]) -> dict[str, object]:
    if len(names) < 2:
        raise ValueError("MRP comparison requires at least two runs")
    runs = [_run(session, name) for name in names]
    reference = runs[0]
    if any((run.order_run_id, run.credit_run_id, run.as_of_date, run.horizon_date)
           != (reference.order_run_id, reference.credit_run_id,
               reference.as_of_date, reference.horizon_date) for run in runs[1:]):
        raise ValueError("MRP comparisons require matched demand, credit and planning dates")
    return {
        "matched_order_run_id": reference.order_run_id,
        "matched_credit_run_id": reference.credit_run_id,
        "as_of": reference.as_of_date.isoformat(),
        "horizon": reference.horizon_date.isoformat(),
        "runs": [_summary_for_run(session, run) for run in runs],
    }


def export_mrp(session: Session, name: str, output_prefix: str | Path) -> dict[str, int]:
    report = mrp_report(session, name)
    prefix = Path(output_prefix)
    exports = {
        "orders": report["order_lines"],
        "production": report["production_plans"],
        "operations": report["operation_plans"],
        "materials": report["material_plans"],
        "services": report["service_plans"],
        "resale": report["resale_plans"],
        "releases": report["releases"],
    }
    counts: dict[str, int] = {}
    for label, rows in exports.items():
        path = prefix.with_name(f"{prefix.name}_{label}.csv")
        path.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = sorted({key for row in rows for key in row}) or ["no_rows"]
        with path.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        counts[label] = len(rows)
    return counts
