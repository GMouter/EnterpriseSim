"""Dated, read-only projections of released production capacity commitments."""

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ManufacturingExecutionRun,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
)
from enterprisesim.manufacturing.models import WorkCentre
from enterprisesim.scheduling.models import (
    ScheduleBatch,
    ScheduleOperation,
    ScheduleOperationSegment,
)

D = Decimal


def _fingerprint(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def capacity_commitment_snapshot(
    session: Session,
    execution_run_name: str,
    as_of: date,
) -> dict[str, object]:
    """Project released scheduled work, without inferring actual execution."""
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == execution_run_name,
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
    if as_of < run.as_of_date or as_of > run.horizon_date:
        raise ValueError("capacity commitment date is outside the execution run")

    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
        ProductionOrder.created_date <= as_of,
    ).order_by(ProductionOrder.id)).all()
    order_ids = [order.id for order in orders]
    events_by_order: dict[int, list[ProductionOrderEvent]] = defaultdict(list)
    if order_ids:
        for event in session.scalars(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id.in_(order_ids),
            ProductionOrderEvent.event_date <= as_of,
        ).order_by(
            ProductionOrderEvent.event_date,
            ProductionOrderEvent.sequence,
            ProductionOrderEvent.id,
        )):
            events_by_order[event.production_order_id].append(event)

    order_revisions = {
        revision.id: revision for revision in session.scalars(
            select(ExecutionPlanRevision).where(
                ExecutionPlanRevision.execution_run_id == run.id,
            )
        )
    }
    work_centres = {
        row.id: row for row in session.scalars(select(WorkCentre))
    }
    detailed: list[dict[str, object]] = []
    by_period: dict[tuple[int, int, str], dict[str, Decimal]] = {}
    unresolved: list[dict[str, object]] = []

    for order in orders:
        events = events_by_order.get(order.id, [])
        status = events[-1].status if events else "awaiting_release"
        release_events = [event for event in events if event.status == "released"]
        if not release_events:
            continue
        if status not in {"released", "cancelled"}:
            continue
        released_at = release_events[-1].event_date
        cancellation_events = [event for event in events if event.status == "cancelled"]
        cancelled_at = cancellation_events[-1].event_date if cancellation_events else None
        revision = order_revisions.get(order.plan_revision_id)
        if revision is None:
            raise ValueError(f"released production order has no valid revision: {order.reference}")

        source_batch = session.get(ScheduleBatch, order.schedule_batch_id)
        if (
            source_batch is None
            or source_batch.schedule_run_id != revision.scheduling_run_id
            or source_batch.facility_id != order.facility_id
        ):
            raise ValueError(f"released order source schedule batch is missing: {order.reference}")
        source_operations = session.scalars(select(ScheduleOperation).where(
            ScheduleOperation.schedule_batch_id == source_batch.id,
        ).order_by(ScheduleOperation.sequence)).all()
        order_operations = session.scalars(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id == order.id,
        ).order_by(ProductionOrderOperation.sequence)).all()
        source_by_sequence = {operation.sequence: operation for operation in source_operations}
        if len(source_by_sequence) != len(source_operations) or len(order_operations) != len(source_operations):
            raise ValueError(f"released order operation lineage is incomplete: {order.reference}")

        for order_operation in order_operations:
            source_operation = source_by_sequence.get(order_operation.sequence)
            if source_operation is None or (
                source_operation.operation_code != order_operation.operation_code
                or source_operation.work_centre_id != order_operation.work_centre_id
                or source_operation.outsourced != order_operation.outsourced
                or source_operation.setup_hours != order_operation.setup_hours
                or source_operation.machine_hours != order_operation.machine_hours
                or source_operation.labour_hours != order_operation.labour_hours
                or source_operation.start_at != order_operation.planned_start_at
                or source_operation.end_at != order_operation.planned_completion_at
            ):
                raise ValueError(
                    f"released order operation differs from its source schedule: {order.reference}"
                )
            if order_operation.outsourced:
                continue
            centre = work_centres.get(order_operation.work_centre_id)
            if (
                centre is None or centre.facility_id != order.facility_id
                or order_operation.work_centre_id is None
            ):
                raise ValueError(f"released order has an invalid work centre: {order.reference}")
            segments = session.scalars(select(ScheduleOperationSegment).where(
                ScheduleOperationSegment.operation_id == source_operation.id,
            ).order_by(ScheduleOperationSegment.sequence)).all()
            if not segments:
                raise ValueError(
                    f"released order operation has no persisted capacity segments: {order.reference}"
                )
            load_by_type: dict[str, dict[str, Decimal]] = {
                "setup": {"machine": D(0), "labour": D(0)},
                "processing": {"machine": D(0), "labour": D(0)},
            }
            seen_sequences: set[int] = set()
            for segment in segments:
                if segment.segment_type not in {"setup", "processing"}:
                    raise ValueError(
                        f"released order has an invalid internal segment: {order.reference}"
                    )
                if segment.end_at <= segment.start_at:
                    raise ValueError(
                        f"released order has an invalid capacity interval: {order.reference}"
                    )
                if segment.start_at.minute or segment.start_at.second or segment.start_at.microsecond:
                    raise ValueError(
                        f"released order segment is not aligned to a capacity slot: {order.reference}"
                    )
                if segment.end_at.date() != segment.start_at.date() or (
                    segment.end_at - segment.start_at
                ).total_seconds() > 3600:
                    raise ValueError(
                        f"released order segment spans unsupported capacity slots: {order.reference}"
                    )
                if segment.sequence in seen_sequences:
                    raise ValueError(
                        f"released order has duplicate capacity segments: {order.reference}"
                    )
                seen_sequences.add(segment.sequence)
                load_by_type[segment.segment_type]["machine"] += segment.machine_load_hours
                load_by_type[segment.segment_type]["labour"] += segment.labour_load_hours
            if (
                load_by_type["setup"]["machine"] != order_operation.setup_hours
                or load_by_type["setup"]["labour"] != order_operation.setup_hours
                or load_by_type["processing"]["machine"] != order_operation.machine_hours
                or load_by_type["processing"]["labour"] != order_operation.labour_hours
            ):
                raise ValueError(
                    f"released order capacity segments do not reconcile to operation workload: "
                    f"{order.reference}"
                )
            for segment in segments:
                if cancelled_at is not None and segment.start_at.date() >= cancelled_at:
                    continue
                unresolved_elapsed = segment.end_at.date() < as_of
                row = {
                    "execution_run_id": run.id,
                    "inventory_run_id": run.inventory_run_id,
                    "production_order_id": order.id,
                    "production_order_reference": order.reference,
                    "plan_revision_id": revision.id,
                    "plan_revision_number": revision.revision_number,
                    "production_order_operation_id": order_operation.id,
                    "operation_sequence": order_operation.sequence,
                    "operation_code": order_operation.operation_code,
                    "facility_id": order.facility_id,
                    "work_centre_id": centre.id,
                    "machine_resource_identity": None,
                    "capacity_resource": f"work-centre:{centre.id}",
                    "segment_sequence": segment.sequence,
                    "segment_type": segment.segment_type,
                    "start_at": segment.start_at.isoformat(),
                    "end_at": segment.end_at.isoformat(),
                    "machine_load_hours": str(segment.machine_load_hours),
                    "labour_load_hours": str(segment.labour_load_hours),
                    "released_at": released_at.isoformat(),
                    "cancelled_at": None if cancelled_at is None else cancelled_at.isoformat(),
                    "unresolved_elapsed_commitment": unresolved_elapsed,
                }
                detailed.append(row)
                key = (
                    order.facility_id,
                    centre.id,
                    segment.start_at.isoformat(),
                )
                period = by_period.setdefault(key, {
                    "machine": D(0),
                    "labour": D(0),
                })
                period["machine"] += segment.machine_load_hours
                period["labour"] += segment.labour_load_hours
                if unresolved_elapsed:
                    unresolved.append(row)

    detailed.sort(key=lambda row: (
        row["start_at"], row["facility_id"], row["work_centre_id"],
        row["production_order_id"], row["operation_sequence"], row["segment_sequence"],
    ))
    periods = [{
        "facility_id": facility_id,
        "work_centre_id": work_centre_id,
        "period_start": period_start,
        "machine_load_hours": str(values["machine"]),
        "labour_load_hours": str(values["labour"]),
    } for (facility_id, work_centre_id, period_start), values in sorted(
        by_period.items(),
        key=lambda item: (
            item[0][2], item[0][0], item[0][1],
        ),
    )]
    payload: dict[str, object] = {
        "execution_run": run.name,
        "execution_run_id": run.id,
        "inventory_run_id": run.inventory_run_id,
        "effective_date": as_of.isoformat(),
        "machine_identity_granularity": "work_centre_only",
        "commitments": detailed,
        "period_totals": periods,
        "unresolved_elapsed_commitments": unresolved,
    }
    payload["fingerprint"] = _fingerprint(payload)
    return payload
