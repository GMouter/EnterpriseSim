"""Comparison and CSV exports for run-isolated production schedules."""

import csv
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.scheduling.models import (
    ScheduleBatch,
    ScheduleCapacityPeriod,
    ScheduleOperation,
    SchedulingRun,
)
from enterprisesim.scheduling.service import schedule_report


def compare_schedules(session: Session, names: list[str]) -> dict[str, object]:
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError("schedule comparison requires at least two unique runs")
    reports = [schedule_report(session, name) for name in names]
    source_mrp_ids = {report["mrp_run_id"] for report in reports}
    if len(source_mrp_ids) != 1:
        raise ValueError("schedule comparison runs must use the same MRP snapshot")
    if len({(report["as_of"], report["horizon"]) for report in reports}) != 1:
        raise ValueError("schedule comparison runs must use the same planning dates")
    return {
        "mrp_run_id": reports[0]["mrp_run_id"],
        "runs": [{
            "run": report["run"], "policy": report["policy"],
            "batch_count": report["batch_count"],
            "scheduled_batch_count": report["scheduled_batch_count"],
            "unscheduled_batch_count": report["unscheduled_batch_count"],
            "fully_scheduled_batch_count": report["fully_scheduled_batch_count"],
            "partial_batch_count": report["partial_batch_count"],
            "required_good_output": report["required_good_output"],
            "planned_good_output": report["planned_good_output"],
            "scheduled_planned_good_output": report["scheduled_planned_good_output"],
            "unscheduled_planned_good_output": report["unscheduled_planned_good_output"],
            "scheduled_good_output": report["scheduled_good_output"],
            "unscheduled_good_output": report["unscheduled_good_output"],
            "late_scheduled_batch_count": report["late_scheduled_batch_count"],
            "service_performance": report["service_performance"],
            "production_by_sku": report["production_by_sku"],
            "customer_order_delivery": report["customer_order_delivery"],
            "material_status_workload": report["material_status_workload"],
            "machine": report["capacity_utilisation"]["machine"],
            "labour": report["capacity_utilisation"]["labour"],
            "capacity_by_facility_month": report["capacity_by_facility_month"],
            "capacity_by_work_centre_month": report["capacity_by_work_centre_month"],
            "bottleneck_assessment": report["bottleneck_assessment"],
            "outsourced_workload_by_sku": report["outsourced_workload_by_sku"],
        } for report in reports],
    }


def export_schedule(session: Session, name: str, output_prefix: str | Path) -> dict[str, str]:
    run = session.scalar(select(SchedulingRun).where(SchedulingRun.name == name))
    if run is None:
        raise ValueError(f"schedule run not found: {name}")
    prefix = Path(output_prefix)
    batch_path = Path(f"{prefix}-batches.csv")
    operation_path = Path(f"{prefix}-operations.csv")
    capacity_path = Path(f"{prefix}-capacity.csv")
    capacity_rollup_path = Path(f"{prefix}-capacity-rollup.csv")
    sku_path = Path(f"{prefix}-production-by-sku.csv")
    order_path = Path(f"{prefix}-customer-orders.csv")
    batches = session.scalars(select(ScheduleBatch).where(
        ScheduleBatch.schedule_run_id == run.id
    ).order_by(ScheduleBatch.id)).all()
    operations = session.scalars(select(ScheduleOperation).where(
        ScheduleOperation.schedule_run_id == run.id
    ).order_by(ScheduleOperation.schedule_batch_id, ScheduleOperation.sequence)).all()
    capacities = session.scalars(select(ScheduleCapacityPeriod).where(
        ScheduleCapacityPeriod.schedule_run_id == run.id
    ).order_by(
        ScheduleCapacityPeriod.period_start, ScheduleCapacityPeriod.resource_type,
        ScheduleCapacityPeriod.facility_id, ScheduleCapacityPeriod.work_centre_id,
    )).all()
    batch_path.parent.mkdir(parents=True, exist_ok=True)
    with batch_path.open("w", newline="", encoding="utf-8") as file:
        fields = [
            "id", "product_id", "facility_id", "batch_sequence",
            "planned_start_quantity", "required_good_output", "planned_good_output",
            "requested_delivery_date", "material_status", "material_ready_date",
            "schedule_status", "unscheduled_reason", "scheduled_start_at",
            "scheduled_completion_at", "source_order_line_ids_json",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for batch in batches:
            writer.writerow({field: getattr(batch, field) for field in fields})
    with operation_path.open("w", newline="", encoding="utf-8") as file:
        fields = [
            "id", "schedule_batch_id", "sequence", "operation_code",
            "work_centre_id", "outsourced", "setup_hours", "machine_hours",
            "labour_hours", "schedule_status", "unscheduled_reason",
            "start_at", "end_at",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for operation in operations:
            writer.writerow({field: getattr(operation, field) for field in fields})
    with capacity_path.open("w", newline="", encoding="utf-8") as file:
        fields = [
            "resource_type", "facility_id", "work_centre_id", "period_start",
            "period_end", "theoretical_capacity_hours", "maintenance_hours",
            "downtime_hours", "scheduled_capacity_hours", "practical_capacity_hours",
            "allocated_hours", "downtime_reason",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for period in capacities:
            writer.writerow({field: getattr(period, field) for field in fields})
    report = schedule_report(session, name)
    with capacity_rollup_path.open("w", newline="", encoding="utf-8") as file:
        rows = [
            *report["capacity_by_facility_month"],
            *report["capacity_by_work_centre_month"],
        ]
        fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else [
            "resource_type", "facility_id", "facility", "period",
            "theoretical_hours", "maintenance_hours", "downtime_hours",
            "scheduled_capacity_hours", "practical_available_hours",
            "scheduled_hours", "scheduled_setup_hours",
            "scheduled_processing_hours", "remaining_hours", "utilization_percent",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    with sku_path.open("w", newline="", encoding="utf-8") as file:
        rows = report["production_by_sku"]
        fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else [
            "product_id", "sku", "batch_count", "required_good_quantity",
            "planned_start_quantity", "planned_good_quantity",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    with order_path.open("w", newline="", encoding="utf-8") as file:
        rows = report["customer_order_delivery"]
        fields = list(dict.fromkeys(key for row in rows for key in row)) if rows else [
            "order_id", "order_reference", "customer_id", "customer",
            "required_good_quantity", "scheduled_quantity", "late_quantity",
            "unresolved_quantity",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return {
        "batches": str(batch_path), "operations": str(operation_path),
        "capacity": str(capacity_path), "capacity_rollup": str(capacity_rollup_path),
        "production_by_sku": str(sku_path),
        "customer_orders": str(order_path),
    }
