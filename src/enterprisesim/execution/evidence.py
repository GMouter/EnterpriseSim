"""Append-only operation-level manufacturing execution evidence."""

import json
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ManufacturingExecutionRun,
    OutsourcedProcessingJob,
    ProductionMaterialEvent,
    ProductionMaterialRequirement,
    ProductionOperationMaterialEvidence,
    ProductionOperationExecutionEvent,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
)
from enterprisesim.models import Supplier
from enterprisesim.procurement.models import (
    PurchaseOrder,
    PurchaseOrderLine,
    SupplierCommercialProfile,
)
from enterprisesim.scheduling.models import ScheduleBatch, SchedulingRun

ZERO = Decimal(0)
QUANTUM = Decimal("0.000001")
EVENT_TYPES = {
    "started", "progress", "suspended", "resumed", "completed",
    "cancelled", "quality_disposition", "handoff", "supplier_started",
    "returned", "reversal",
}


def _quantity(value: Decimal | None, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a non-negative finite Decimal")
    rounded = value.quantize(QUANTUM)
    if rounded != value:
        raise ValueError(f"{name} must use at most six decimal places")
    return rounded


def _text(value: str | None, name: str, maximum: int, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    normalized = value.strip()
    if required and not normalized:
        raise ValueError(f"{name} is required")
    if len(normalized) > maximum:
        raise ValueError(f"{name} cannot exceed {maximum} characters")
    return normalized


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _lock_run(session: Session, run_name: str) -> ManufacturingExecutionRun:
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == run_name,
    ).with_for_update())
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {run_name}")
    return run


def _load_operation(
    session: Session,
    run: ManufacturingExecutionRun,
    order_reference: str,
    operation_sequence: int,
) -> tuple[ProductionOrder, ProductionOrderOperation, ExecutionPlanRevision]:
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
        ProductionOrder.reference == order_reference,
    ).with_for_update())
    if order is None:
        raise ValueError(f"production order not found in execution run: {order_reference}")
    operation = session.scalar(select(ProductionOrderOperation).where(
        ProductionOrderOperation.production_order_id == order.id,
        ProductionOrderOperation.sequence == operation_sequence,
    ))
    if operation is None:
        raise ValueError(
            f"production operation not found: {order_reference}/{operation_sequence}"
        )
    revision = session.get(ExecutionPlanRevision, order.plan_revision_id)
    if revision is None or revision.execution_run_id != run.id:
        raise ValueError("production operation has invalid planning revision lineage")
    schedule = session.get(SchedulingRun, revision.scheduling_run_id)
    batch = session.get(ScheduleBatch, order.schedule_batch_id)
    if (
        schedule is None or batch is None
        or batch.schedule_run_id != schedule.id
        or batch.facility_id != order.facility_id
        or batch.product_id != order.product_id
    ):
        raise ValueError("production operation does not match its frozen schedule lineage")
    from enterprisesim.execution.service import _routing_snapshot

    routing_snapshot, source_operations = _routing_snapshot(session, batch)
    try:
        frozen_routing = json.loads(order.frozen_routing_json)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("production order has invalid frozen routing data") from error
    if frozen_routing != routing_snapshot or operation.sequence > len(source_operations):
        raise ValueError("production order routing snapshot no longer matches its schedule")
    source_operation = source_operations[operation.sequence - 1]
    source_values = (
        source_operation.sequence,
        source_operation.operation_code,
        source_operation.work_centre_id,
        source_operation.outsourced,
        source_operation.setup_hours,
        source_operation.machine_hours,
        source_operation.labour_hours,
        source_operation.input_quantity,
        source_operation.output_quantity,
        source_operation.yield_fraction,
        source_operation.start_at,
        source_operation.end_at,
        source_operation.external_lead_days,
    )
    frozen_values = (
        operation.sequence,
        operation.operation_code,
        operation.work_centre_id,
        operation.outsourced,
        operation.setup_hours,
        operation.machine_hours,
        operation.labour_hours,
        operation.input_quantity,
        operation.output_quantity,
        operation.yield_fraction,
        operation.planned_start_at,
        operation.planned_completion_at,
        operation.external_lead_days,
    )
    if frozen_values != source_values:
        raise ValueError("production operation no longer matches its frozen routing source")
    if (
        operation.sequence <= 0
        or operation.input_quantity <= 0
        or operation.output_quantity <= 0
    ):
        raise ValueError("production operation frozen routing is invalid")
    return order, operation, revision


def _release_date(
    session: Session, order: ProductionOrder, as_of: datetime,
) -> tuple[datetime | None, datetime | None]:
    rows = session.scalars(select(ProductionOrderEvent).where(
        ProductionOrderEvent.production_order_id == order.id,
        ProductionOrderEvent.event_date <= as_of.date(),
    ).order_by(
        ProductionOrderEvent.event_date,
        ProductionOrderEvent.sequence,
    )).all()
    released = [row for row in rows if row.status == "released"]
    cancelled = [row for row in rows if row.status == "cancelled"]
    release_at = None if not released else datetime.combine(
        released[-1].event_date, datetime.min.time(),
    )
    cancellation_at = None if not cancelled else datetime.combine(
        cancelled[-1].event_date, datetime.min.time(),
    )
    if cancellation_at is not None and (
        release_at is None or cancellation_at >= release_at
    ):
        return release_at, cancellation_at
    return release_at, None


def _job_for_event(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    operation: ProductionOrderOperation,
    external_reference: str | None,
) -> OutsourcedProcessingJob | None:
    if external_reference is None:
        return None
    job = session.scalar(select(OutsourcedProcessingJob).where(
        OutsourcedProcessingJob.execution_run_id == run.id,
        OutsourcedProcessingJob.production_order_id == order.id,
        OutsourcedProcessingJob.operation_id == operation.id,
        OutsourcedProcessingJob.external_reference == external_reference,
    ))
    if job is None:
        raise ValueError(f"outsourced processing job not found: {external_reference}")
    return job


def _state_from_events(
    order: ProductionOrder,
    operation: ProductionOrderOperation,
    events: list[ProductionOperationExecutionEvent],
    as_of: datetime,
    *,
    validate: bool,
    job: OutsourcedProcessingJob | None = None,
    released_at: datetime | None = None,
    order_cancelled: bool = False,
) -> dict[str, object]:
    visible = [row for row in events if row.effective_at <= as_of]
    reversals = [
        row for row in visible
        if row.event_type == "reversal" and row.reverses_event_id is not None
    ]
    reversed_ids = {row.reverses_event_id for row in reversals}
    active = [
        row for row in visible
        if row.event_type != "reversal" and row.id not in reversed_ids
    ]
    state = "released_not_started" if released_at is not None else "not_released"
    started_at = None
    finished_at = None
    processed_input = ZERO
    handed_off = ZERO
    returned = ZERO
    accepted = ZERO
    rejected = ZERO
    machine_hours = ZERO
    labour_hours = ZERO
    supplier_started_at = None
    pending = ZERO
    last_event_at = None
    validation_error = None
    suspension_start = None
    suspension_periods: list[dict[str, object]] = []

    def fail(message: str) -> None:
        nonlocal validation_error
        if validation_error is None:
            validation_error = message

    if job is not None and (
        job.operation_id != operation.id
        or job.production_order_id != order.id
        or job.execution_run_id != order.execution_run_id
    ):
        fail("outsourced job lineage does not match the frozen operation")

    for row in active:
        kind = row.event_type
        if released_at is None:
            fail("only released production orders can record execution")
        elif row.effective_at.date() < released_at.date():
            fail("operation execution cannot predate production release")
        if last_event_at is not None and row.effective_at < last_event_at:
            fail("operation execution events are not chronological")
        last_event_at = row.effective_at

        if kind == "started":
            if operation.outsourced or state != "released_not_started":
                fail("only an unstarted internal operation can start")
            state = "started"
            started_at = row.effective_at
        elif kind == "handoff":
            if not operation.outsourced or state != "released_not_started":
                fail("only an unstarted outsourced operation can be handed off")
            if job is None or row.outsourced_job_id != job.id:
                fail("outsourced handoff requires a linked external processing job")
            if row.quantity != operation.input_quantity:
                fail("outsourced handoff must transfer the complete planned batch")
            if job.authorized_input_quantity != operation.input_quantity:
                fail("outsourced job quantity differs from the frozen operation input")
            handed_off += row.quantity or ZERO
            state = "started"
            started_at = row.effective_at
        elif kind == "supplier_started":
            if not operation.outsourced or state not in {"started", "partially_completed"}:
                fail("supplier processing can start only after outsourced handoff")
            if supplier_started_at is not None:
                fail("outsourced processing start was recorded more than once")
            supplier_started_at = row.effective_at
        elif kind == "progress":
            if operation.outsourced or state not in {"started", "partially_completed"}:
                fail("internal progress requires an active internal operation")
            quantity = row.quantity or ZERO
            processed_input += quantity
            if processed_input > operation.input_quantity:
                fail("processed quantity exceeds the frozen operation input")
            machine_hours += row.machine_hours or ZERO
            labour_hours += row.labour_hours or ZERO
            state = "partially_completed"
        elif kind == "returned":
            if not operation.outsourced or state not in {"started", "partially_completed"}:
                fail("outsourced return requires an active external processing job")
            if supplier_started_at is None:
                fail("outsourced return requires recorded supplier processing start")
            returned += row.quantity or ZERO
            if returned > operation.output_quantity:
                fail("returned quantity exceeds the frozen operation output")
            state = "partially_completed"
        elif kind == "quality_disposition":
            if state not in {"started", "partially_completed"}:
                fail("quality disposition requires an active operation")
            quantity = row.quantity or ZERO
            produced = (
                returned if operation.outsourced
                else (processed_input * operation.yield_fraction).quantize(QUANTUM)
            )
            pending = produced - accepted - rejected
            if quantity <= 0 or quantity > pending:
                fail("quality disposition exceeds pending inspection quantity")
            if row.quality_disposition == "accepted":
                accepted += quantity
            elif row.quality_disposition == "rejected":
                rejected += quantity
            else:
                fail("quality disposition must be accepted or rejected")
            state = "partially_completed"
        elif kind == "suspended":
            if state not in {"started", "partially_completed"}:
                fail("only active operations can be suspended")
            state = "suspended"
            suspension_start = row.effective_at
        elif kind == "resumed":
            if state != "suspended":
                fail("only suspended operations can be resumed")
            if suspension_start is not None:
                suspension_periods.append({
                    "suspended_at": suspension_start.isoformat(),
                    "resumed_at": row.effective_at.isoformat(),
                    "duration_seconds": int(
                        (row.effective_at - suspension_start).total_seconds(),
                    ),
                })
                suspension_start = None
            state = "partially_completed" if (
                processed_input > 0 or returned > 0
            ) else "started"
        elif kind == "completed":
            if state not in {"started", "partially_completed"}:
                fail("only an active operation can be completed")
            if operation.outsourced:
                if handed_off != operation.input_quantity:
                    fail("outsourced completion lacks a full-batch handoff")
                if returned != operation.output_quantity:
                    fail("outsourced completion does not reconcile returned quantity")
                produced = returned
            else:
                if processed_input != operation.input_quantity:
                    fail("internal completion does not reconcile processed input")
                produced = (processed_input * operation.yield_fraction).quantize(QUANTUM)
                if produced != operation.output_quantity:
                    fail("frozen operation input, yield and output quantities do not reconcile")
            if accepted + rejected != produced:
                fail("operation completion requires complete quality disposition")
            state = "completed"
            finished_at = row.effective_at
        elif kind == "cancelled":
            if state in {"not_released", "released_not_started", "completed", "cancelled"}:
                fail("operation cancellation requires active execution")
            if suspension_start is not None:
                suspension_periods.append({
                    "suspended_at": suspension_start.isoformat(),
                    "resumed_at": row.effective_at.isoformat(),
                    "duration_seconds": int(
                        (row.effective_at - suspension_start).total_seconds(),
                    ),
                })
                suspension_start = None
            state = "cancelled"
            finished_at = row.effective_at

    produced = returned if operation.outsourced else (
        processed_input * operation.yield_fraction
    ).quantize(QUANTUM)
    pending = max(ZERO, produced - accepted - rejected)
    if suspension_start is not None:
        suspended_through = None if order_cancelled else as_of
        suspension_periods.append({
            "suspended_at": suspension_start.isoformat(),
            "resumed_at": None,
            "duration_seconds": (
                None if suspended_through is None else int(
                    (suspended_through - suspension_start).total_seconds(),
                )
            ),
        })
    if order_cancelled and state not in {"completed", "cancelled"}:
        state = "cancelled"
    if validate and validation_error is not None:
        raise ValueError(validation_error)

    resource_evidence_complete = operation.outsourced or (
        processed_input == 0
        or all(row.machine_hours is not None and row.labour_hours is not None
               for row in active if row.event_type == "progress")
    )
    resource_reconciled = operation.outsourced or (
        state == "completed"
        and resource_evidence_complete
        and machine_hours <= operation.machine_hours + operation.setup_hours
        and labour_hours <= operation.labour_hours
    )
    quantity_reconciled = (
        state == "completed"
        and (handed_off == operation.input_quantity if operation.outsourced
             else processed_input == operation.input_quantity)
        and accepted + rejected == operation.output_quantity
    )
    return {
        "state": state,
        "released_at": None if released_at is None else released_at.isoformat(),
        "actual_started_at": None if started_at is None else started_at.isoformat(),
        "supplier_started_at": (
            None if supplier_started_at is None else supplier_started_at.isoformat()
        ),
        "actual_finished_at": None if finished_at is None else finished_at.isoformat(),
        "suspension_periods": suspension_periods,
        "processed_input_quantity": str(processed_input),
        "handed_off_quantity": str(handed_off),
        "returned_quantity": str(returned),
        "produced_output_quantity": str(produced),
        "accepted_quantity": str(accepted),
        "rejected_quantity": str(rejected),
        "quantity_awaiting_disposition": str(pending),
        "actual_machine_hours": str(machine_hours),
        "actual_labour_hours": str(labour_hours),
        "quantity_reconciled": quantity_reconciled,
        "resource_evidence_complete": resource_evidence_complete,
        "resource_reconciled": resource_reconciled,
        "validation_error": validation_error,
    }


def register_outsourced_processing_job(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    operation_sequence: int,
    supplier_id: int,
    external_reference: str,
    authorized_input_quantity: Decimal,
    quantity_unit: str,
    *,
    purchase_order_line_id: int | None = None,
    source: str = "operator",
) -> dict[str, object]:
    external_reference = _text(
        external_reference, "outsourced external reference", 120, required=True,
    )
    quantity_unit = _text(quantity_unit, "outsourced quantity unit", 30, required=True)
    source = _text(source, "evidence source", 60, required=True)
    assert external_reference is not None
    assert quantity_unit is not None
    assert source is not None
    authorized_input_quantity = _quantity(
        authorized_input_quantity, "authorized outsourced input quantity",
    )
    with session.begin():
        run = _lock_run(session, execution_run_name)
        order, operation, _ = _load_operation(
            session, run, order_reference, operation_sequence,
        )
        if not operation.outsourced:
            raise ValueError("external processing jobs can only link outsourced operations")
        release_at, cancelled_at = _release_date(
            session, order, _utc_now_naive(),
        )
        if release_at is None or cancelled_at is not None:
            raise ValueError("outsourced processing job requires a released, active order")
        if authorized_input_quantity != operation.input_quantity:
            raise ValueError("partial-batch outsourced processing is not supported")
        supplier = session.get(Supplier, supplier_id)
        if supplier is None or supplier.company_id != run.company_id:
            raise ValueError("outsourced processing supplier does not belong to execution company")
        purchase_line = None
        if purchase_order_line_id is not None:
            purchase_line = session.get(PurchaseOrderLine, purchase_order_line_id)
            purchase_order = None if purchase_line is None else session.get(
                PurchaseOrder, purchase_line.order_id,
            )
            purchase_profile = None if purchase_line is None else session.get(
                SupplierCommercialProfile, purchase_line.profile_id,
            )
            if (
                purchase_line is None or purchase_order is None
                or purchase_line.run_id != run.procurement_run_id
                or purchase_order.supplier_id != supplier_id
                or purchase_order.facility_id != order.facility_id
                or purchase_profile is None
                or purchase_profile.supply_type != "outsourced_processing"
            ):
                raise ValueError("purchase-order line does not match supplier and execution lineage")
        existing = session.scalar(select(OutsourcedProcessingJob).where(
            OutsourcedProcessingJob.execution_run_id == run.id,
            OutsourcedProcessingJob.external_reference == external_reference,
        ))
        expected = (
            order.id, operation.id, supplier_id, purchase_order_line_id,
            authorized_input_quantity, quantity_unit, source,
        )
        if existing is not None:
            actual = (
                existing.production_order_id, existing.operation_id,
                existing.supplier_id, existing.purchase_order_line_id,
                existing.authorized_input_quantity, existing.quantity_unit,
                existing.source,
            )
            if actual != expected:
                raise ValueError("outsourced job reference was reused with different input")
            return {
                "job_id": existing.id,
                "external_reference": existing.external_reference,
                "idempotent_replay": True,
            }
        job = OutsourcedProcessingJob(
            execution_run_id=run.id,
            production_order_id=order.id,
            operation_id=operation.id,
            supplier_id=supplier_id,
            purchase_order_line_id=purchase_order_line_id,
            external_reference=external_reference,
            authorized_input_quantity=authorized_input_quantity,
            quantity_unit=quantity_unit,
            source=source,
            created_at=_utc_now_naive(),
        )
        session.add(job)
        session.flush()
        return {
            "job_id": job.id,
            "external_reference": job.external_reference,
            "idempotent_replay": False,
        }


def _validate_predecessor(
    session: Session,
    order: ProductionOrder,
    operation: ProductionOrderOperation,
    effective_at: datetime,
) -> None:
    if operation.sequence == 1:
        return
    predecessor = session.scalar(select(ProductionOrderOperation).where(
        ProductionOrderOperation.production_order_id == order.id,
        ProductionOrderOperation.sequence == operation.sequence - 1,
    ))
    if predecessor is None:
        raise ValueError("production routing predecessor is missing")
    events = session.scalars(select(ProductionOperationExecutionEvent).where(
        ProductionOperationExecutionEvent.operation_id == predecessor.id,
    ).order_by(ProductionOperationExecutionEvent.sequence)).all()
    predecessor_job = session.scalar(select(OutsourcedProcessingJob).where(
        OutsourcedProcessingJob.operation_id == predecessor.id,
    ))
    released_at, cancelled_at = _release_date(session, order, effective_at)
    state = _state_from_events(
        order, predecessor, events, effective_at, validate=True,
        job=predecessor_job,
        released_at=released_at,
        order_cancelled=cancelled_at is not None,
    )
    if (
        state["state"] != "completed"
        or Decimal(state["accepted_quantity"]) != operation.input_quantity
    ):
        raise ValueError(
            "partial-batch transfer is unsupported; predecessor must be complete "
            "with accepted output matching the next operation input"
        )
    predecessor_finished_at = state["actual_finished_at"]
    if predecessor_finished_at is None or datetime.fromisoformat(
        predecessor_finished_at,
    ) >= effective_at:
        raise ValueError(
            "downstream operation must start strictly after predecessor completion; "
            "same-timestamp cross-operation ordering is ambiguous"
        )


def _event_payload(
    *,
    event_type: str,
    effective_at: datetime,
    quantity: Decimal | None,
    quality_disposition: str | None,
    machine_hours: Decimal | None,
    labour_hours: Decimal | None,
    source: str,
    source_reference: str | None,
    reason: str,
    outsourced_job_id: int | None,
    reverses_event_id: int | None,
) -> dict[str, object]:
    return {
        "event_type": event_type,
        "effective_at": effective_at.isoformat(),
        "quantity": None if quantity is None else str(quantity),
        "quality_disposition": quality_disposition,
        "machine_hours": None if machine_hours is None else str(machine_hours),
        "labour_hours": None if labour_hours is None else str(labour_hours),
        "source": source,
        "source_reference": source_reference,
        "reason": reason,
        "outsourced_job_id": outsourced_job_id,
        "reverses_event_id": reverses_event_id,
    }


def record_operation_execution_event(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    operation_sequence: int,
    event_type: str,
    effective_at: datetime,
    idempotency_key: str,
    *,
    quantity: Decimal | None = None,
    quality_disposition: str | None = None,
    actual_machine_hours: Decimal | None = None,
    actual_labour_hours: Decimal | None = None,
    source: str = "operator",
    source_reference: str | None = None,
    reason: str = "",
    outsourced_job_reference: str | None = None,
    reverses_event_id: int | None = None,
) -> dict[str, object]:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unsupported production operation event type: {event_type}")
    if effective_at.tzinfo is not None:
        raise ValueError("effective timestamp must be timezone-naive; no implicit timezone conversion")
    if effective_at > _utc_now_naive():
        raise ValueError("execution evidence cannot be effective in the future")
    idempotency_key = _text(
        idempotency_key, "execution idempotency key", 120, required=True,
    )
    source = _text(source, "evidence source", 60, required=True)
    source_reference = _text(
        source_reference, "evidence source reference", 120, required=False,
    )
    reason = _text(
        reason, "execution event reason", 300,
        required=event_type in {"suspended", "cancelled", "reversal"},
    )
    outsourced_job_reference = _text(
        outsourced_job_reference, "outsourced job reference", 120, required=False,
    )
    assert idempotency_key is not None
    assert source is not None
    assert reason is not None
    if quantity is not None:
        quantity = _quantity(quantity, "execution event quantity")
    if actual_machine_hours is not None:
        actual_machine_hours = _quantity(actual_machine_hours, "actual machine hours")
    if actual_labour_hours is not None:
        actual_labour_hours = _quantity(actual_labour_hours, "actual labour hours")
    if event_type == "quality_disposition":
        if quality_disposition not in {"accepted", "rejected"} or quantity is None or quantity <= 0:
            raise ValueError("quality disposition requires a positive quantity and accepted/rejected status")
    elif quality_disposition is not None:
        raise ValueError("quality disposition status is valid only for quality events")
    if event_type == "progress":
        if quantity is None or quantity <= 0:
            raise ValueError("progress event requires positive processed input quantity")
        if actual_machine_hours is None or actual_labour_hours is None:
            raise ValueError("internal progress requires actual machine and direct labour hours")
    elif actual_machine_hours is not None or actual_labour_hours is not None:
        raise ValueError("resource hours are recorded only with internal progress events")
    if event_type in {"handoff", "returned"} and (quantity is None or quantity <= 0):
        raise ValueError(f"{event_type} event requires a positive quantity")
    if event_type == "reversal":
        if reverses_event_id is None:
            raise ValueError("reversal event requires the event identifier being reversed")
    elif reverses_event_id is not None:
        raise ValueError("reversed event identifier is valid only for reversal events")

    with session.begin():
        run = _lock_run(session, execution_run_name)
        order, operation, revision = _load_operation(
            session, run, order_reference, operation_sequence,
        )
        release_at, cancelled_at = _release_date(session, order, effective_at)
        if release_at is None:
            raise ValueError("only released production orders can record execution")
        if cancelled_at is not None and cancelled_at.date() <= effective_at.date():
            raise ValueError("cancelled production orders cannot record execution")
        if effective_at.date() < release_at.date():
            raise ValueError("operation cannot start before production order release")
        job = _job_for_event(
            session, run, order, operation, outsourced_job_reference,
        )
        if operation.outsourced and job is None:
            raise ValueError("outsourced operation events require a linked external processing job")
        if not operation.outsourced and outsourced_job_reference is not None:
            raise ValueError("internal operation events cannot reference outsourced processing jobs")
        if operation.outsourced and event_type not in {
            "handoff", "supplier_started", "returned", "quality_disposition",
            "suspended", "resumed", "completed", "cancelled", "reversal",
        }:
            raise ValueError("outsourced operations require outsourced processing evidence")
        if not operation.outsourced and event_type in {
            "handoff", "supplier_started", "returned",
        }:
            raise ValueError("outsourced processing events cannot be used for internal operations")
        if event_type in {"started", "handoff"}:
            _validate_predecessor(session, order, operation, effective_at)
        if event_type in {"handoff", "supplier_started", "returned"} and job is None:
            raise ValueError("outsourced processing evidence requires a registered external job")

        existing = session.scalar(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.execution_run_id == run.id,
            ProductionOperationExecutionEvent.idempotency_key == idempotency_key,
        ))
        job_id = None if job is None else job.id
        payload = _event_payload(
            event_type=event_type,
            effective_at=effective_at,
            quantity=quantity,
            quality_disposition=quality_disposition,
            machine_hours=actual_machine_hours,
            labour_hours=actual_labour_hours,
            source=source,
            source_reference=source_reference,
            reason=reason,
            outsourced_job_id=job_id,
            reverses_event_id=reverses_event_id,
        )
        if existing is not None:
            saved = {
                "event_type": existing.event_type,
                "effective_at": existing.effective_at.isoformat(),
                "quantity": None if existing.quantity is None else str(existing.quantity),
                "quality_disposition": existing.quality_disposition,
                "machine_hours": None if existing.machine_hours is None else str(existing.machine_hours),
                "labour_hours": None if existing.labour_hours is None else str(existing.labour_hours),
                "source": existing.source,
                "source_reference": existing.source_reference,
                "reason": existing.reason,
                "outsourced_job_id": existing.outsourced_job_id,
                "reverses_event_id": existing.reverses_event_id,
            }
            if (
                existing.operation_id != operation.id
                or saved != payload
            ):
                raise ValueError("execution idempotency key was reused with different input")
            return {
                "event_id": existing.id,
                "sequence": existing.sequence,
                "idempotent_replay": True,
            }

        previous = session.scalar(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.operation_id == operation.id,
        ).order_by(
            ProductionOperationExecutionEvent.sequence.desc(),
        ).limit(1))
        if previous is not None and effective_at < previous.effective_at:
            raise ValueError("operation execution events must be entered chronologically")
        if event_type == "reversal":
            target = session.get(
                ProductionOperationExecutionEvent, reverses_event_id,
            )
            if (
                target is None or target.operation_id != operation.id
                or target.event_type == "reversal"
                or previous is None or target.id != previous.id
            ):
                raise ValueError("only the latest unreversed operation event can be reversed")
            already_reversed = session.scalar(select(
                ProductionOperationExecutionEvent.id,
            ).where(
                ProductionOperationExecutionEvent.reverses_event_id == target.id,
            ))
            if already_reversed is not None:
                raise ValueError("execution event was already reversed")
            later_operations = session.scalars(select(
                ProductionOrderOperation,
            ).where(
                ProductionOrderOperation.production_order_id == order.id,
                ProductionOrderOperation.sequence > operation.sequence,
            )).all()
            if later_operations:
                later_ids = [row.id for row in later_operations]
                later_events = session.scalars(select(
                    ProductionOperationExecutionEvent,
                ).where(
                    ProductionOperationExecutionEvent.operation_id.in_(later_ids),
                )).all()
                reversed_descendant_ids = {
                    row.reverses_event_id for row in later_events
                    if row.event_type == "reversal"
                    and row.reverses_event_id is not None
                }
                if any(
                    row.event_type != "reversal"
                    and row.id not in reversed_descendant_ids
                    and row.effective_at >= target.effective_at
                    for row in later_events
                ):
                    raise ValueError(
                        "cannot reverse evidence after downstream operation activity; "
                        "reverse downstream evidence first"
                    )
        material_support = {
            "status": "not_applicable",
            "material_event_ids": [],
        }
        if event_type in {"progress", "handoff"}:
            operation_history = session.scalars(select(
                ProductionOperationExecutionEvent,
            ).where(
                ProductionOperationExecutionEvent.operation_id == operation.id,
                ProductionOperationExecutionEvent.effective_at <= effective_at,
            ).order_by(
                ProductionOperationExecutionEvent.sequence,
            )).all()
            prior_state = _state_from_events(
                order, operation, operation_history, effective_at,
                validate=True, job=job, released_at=release_at,
                order_cancelled=cancelled_at is not None,
            )
            if prior_state["validation_error"] is not None:
                raise ValueError(prior_state["validation_error"])
            cumulative_input = Decimal(
                prior_state[
                    "handed_off_quantity" if operation.outsourced
                    else "processed_input_quantity"
                ],
            ) + (quantity or ZERO)
            from enterprisesim.execution.materials import (
                validate_operation_material_support,
            )

            material_support = validate_operation_material_support(
                session,
                order,
                operation,
                cumulative_input,
                effective_at,
                event_type=event_type,
                outsourced_job_id=job_id,
            )
        event_row = ProductionOperationExecutionEvent(
            execution_run_id=run.id,
            production_order_id=order.id,
            operation_id=operation.id,
            plan_revision_id=revision.id,
            outsourced_job_id=job_id,
            sequence=1 if previous is None else previous.sequence + 1,
            event_type=event_type,
            effective_at=effective_at,
            recorded_at=_utc_now_naive(),
            quantity=quantity,
            quantity_unit=(
                job.quantity_unit if job is not None
                else "operation_units" if quantity is not None
                else None
            ),
            quality_disposition=quality_disposition,
            accepted_quantity=(
                quantity if quality_disposition == "accepted" else ZERO
            ),
            rejected_quantity=(
                quantity if quality_disposition == "rejected" else ZERO
            ),
            machine_hours=actual_machine_hours,
            labour_hours=actual_labour_hours,
            source=source,
            source_reference=source_reference,
            idempotency_key=idempotency_key,
            reason=reason,
            reverses_event_id=reverses_event_id,
            detail_json=json.dumps(
                {
                    "operational_only": True,
                    "inventory_reconciled": False,
                    "material_support": material_support["status"],
                    "material_event_ids": material_support["material_event_ids"],
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        session.add(event_row)
        session.flush()
        for material_event_id in material_support["material_event_ids"]:
            material_event = session.get(
                ProductionMaterialEvent, material_event_id,
            )
            if (
                material_event is None
                or material_event.production_order_id != order.id
                or material_event.operation_id != operation.id
            ):
                raise ValueError(
                    "operation material evidence does not match the frozen order and routing"
                )
            session.add(ProductionOperationMaterialEvidence(
                execution_event_id=event_row.id,
                material_event_id=material_event.id,
            ))
        session.flush()
        events = session.scalars(select(
            ProductionOperationExecutionEvent,
        ).where(
            ProductionOperationExecutionEvent.operation_id == operation.id,
        ).order_by(
            ProductionOperationExecutionEvent.sequence,
        )).all()
        released_at, cancelled_at = _release_date(session, order, effective_at)
        if event_type == "reversal":
            state = _state_from_events(
                order, operation, events, effective_at, validate=False, job=job,
                released_at=released_at,
                order_cancelled=cancelled_at is not None,
            )
            if state["validation_error"] is not None:
                raise ValueError(state["validation_error"])
        else:
            state = _state_from_events(
                order, operation, events, effective_at, validate=False, job=job,
                released_at=released_at,
                order_cancelled=cancelled_at is not None,
            )
            if state["validation_error"] is not None:
                raise ValueError(state["validation_error"])
        return {
            "event_id": event_row.id,
            "sequence": event_row.sequence,
            "event_type": event_type,
            "effective_at": effective_at.isoformat(),
            "idempotent_replay": False,
        }


def _event_rows_for_run(
    session: Session, run: ManufacturingExecutionRun, as_of: datetime,
) -> list[ProductionOperationExecutionEvent]:
    return session.scalars(select(
        ProductionOperationExecutionEvent,
    ).where(
        ProductionOperationExecutionEvent.execution_run_id == run.id,
        ProductionOperationExecutionEvent.effective_at <= as_of,
    ).order_by(
        ProductionOperationExecutionEvent.operation_id,
        ProductionOperationExecutionEvent.sequence,
    )).all()


def production_operation_execution_report(
    session: Session,
    execution_run_name: str,
    as_of: datetime,
) -> dict[str, object]:
    if as_of.tzinfo is not None:
        raise ValueError("report timestamp must be timezone-naive")
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == execution_run_name,
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
    if as_of.date() < run.as_of_date:
        raise ValueError("execution report timestamp precedes the execution run")
    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
    ).order_by(ProductionOrder.reference)).all()
    operations = session.scalars(select(ProductionOrderOperation).join(
        ProductionOrder,
        ProductionOrder.id == ProductionOrderOperation.production_order_id,
    ).where(
        ProductionOrder.execution_run_id == run.id,
    ).order_by(
        ProductionOrder.reference, ProductionOrderOperation.sequence,
    )).all()
    rows = _event_rows_for_run(session, run, as_of)
    by_operation: dict[int, list[ProductionOperationExecutionEvent]] = {}
    for row in rows:
        by_operation.setdefault(row.operation_id, []).append(row)
    orders_by_id = {row.id: row for row in orders}
    jobs = {
        row.operation_id: row for row in session.scalars(select(
            OutsourcedProcessingJob,
        ).where(OutsourcedProcessingJob.execution_run_id == run.id))
    }
    result = []
    elapsed_without_evidence = []
    complete_and_reconciled = []
    linked_material_event_ids: dict[int, list[int]] = {}
    if rows and inspect(session.get_bind()).has_table(
        ProductionOperationMaterialEvidence.__tablename__,
    ):
        for execution_event_id, material_event_id in session.execute(select(
            ProductionOperationMaterialEvidence.execution_event_id,
            ProductionOperationMaterialEvidence.material_event_id,
        ).where(
            ProductionOperationMaterialEvidence.execution_event_id.in_(
                [row.id for row in rows],
            ),
        )):
            linked_material_event_ids.setdefault(execution_event_id, []).append(
                material_event_id,
            )
    for operation in operations:
        order = orders_by_id[operation.production_order_id]
        events = by_operation.get(operation.id, [])
        released_at, cancelled_at = _release_date(session, order, as_of)
        state = _state_from_events(
            order, operation, events, as_of, validate=False,
            job=jobs.get(operation.id),
            released_at=released_at,
            order_cancelled=cancelled_at is not None,
        )
        planned_end = operation.planned_completion_at
        unresolved_elapsed = (
            planned_end is not None and planned_end < as_of
            and state["released_at"] is not None
            and state["state"] != "completed"
            and not (
                state["state"] == "cancelled"
                and state["actual_started_at"] is None
            )
        )
        complete_reconciled = (
            state["state"] == "completed"
            and state["quantity_reconciled"]
            and state["resource_reconciled"]
            and state["validation_error"] is None
        )
        material_requirements = session.scalars(select(
            ProductionMaterialRequirement,
        ).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.operation_id == operation.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        )).all()
        material_activity = [
            row for row in events
            if row.event_type == ("handoff" if operation.outsourced else "progress")
        ]
        reversed_execution_ids = {
            row.reverses_event_id for row in events
            if row.event_type == "reversal"
            and row.reverses_event_id is not None
        }
        active_material_activity = [
            row for row in material_activity
            if row.id not in reversed_execution_ids
        ]
        evidence_ids = sorted({
            material_event_id
            for row in active_material_activity
            for material_event_id in linked_material_event_ids.get(row.id, [])
        })
        if not material_requirements:
            material_evidence_state = (
                "not_allocated_by_frozen_bom" if material_activity
                else "no_operation_material_allocation"
            )
        elif not active_material_activity:
            material_evidence_state = "awaiting_operation_material_evidence"
        elif any(
            not linked_material_event_ids.get(row.id)
            for row in active_material_activity
        ):
            material_evidence_state = "historical_unreconciled"
        else:
            linked_material_events = session.scalars(select(
                ProductionMaterialEvent,
            ).where(
                ProductionMaterialEvent.id.in_(evidence_ids),
            )).all()
            if any(
                row.production_order_id != order.id
                or row.operation_id != operation.id
                or row.event_type not in {"consumed", "external_handoff"}
                for row in linked_material_events
            ):
                material_evidence_state = "unresolved_discrepancy"
            else:
                material_evidence_state = "supported"
        row = {
            "production_order": order.reference,
            "operation_sequence": operation.sequence,
            "operation_code": operation.operation_code,
            "outsourced": operation.outsourced,
            "work_centre_id": operation.work_centre_id,
            "facility_id": order.facility_id,
            "plan_revision_id": order.plan_revision_id,
            "planned_start_at": (
                None if operation.planned_start_at is None
                else operation.planned_start_at.isoformat()
            ),
            "planned_finish_at": (
                None if operation.planned_completion_at is None
                else operation.planned_completion_at.isoformat()
            ),
            "planned_input_quantity": str(operation.input_quantity),
            "planned_output_quantity": str(operation.output_quantity),
            "planned_machine_hours": str(operation.machine_hours),
            "planned_setup_hours": str(operation.setup_hours),
            "planned_labour_hours": str(operation.labour_hours),
            **state,
            "outstanding_accepted_quantity": str(max(
                ZERO,
                operation.output_quantity - Decimal(state["accepted_quantity"]),
            )),
            "outstanding_input_quantity": str(max(
                ZERO,
                operation.input_quantity - Decimal(
                    state["handed_off_quantity"] if operation.outsourced
                    else state["processed_input_quantity"]
                ),
            )),
            "outstanding_output_quantity": str(max(
                ZERO,
                operation.output_quantity
                - Decimal(state["produced_output_quantity"]),
            )),
            "machine_hours_variance": (
                None if state["state"] != "completed" or operation.outsourced
                else str(
                    Decimal(state["actual_machine_hours"])
                    - operation.machine_hours - operation.setup_hours
                )
            ),
            "labour_hours_variance": (
                None if state["state"] != "completed" or operation.outsourced
                else str(
                    Decimal(state["actual_labour_hours"])
                    - operation.labour_hours
                )
            ),
            "resource_usage_within_plan": (
                None if state["state"] != "completed" or operation.outsourced
                else (
                    Decimal(state["actual_machine_hours"])
                    <= operation.machine_hours + operation.setup_hours
                    and Decimal(state["actual_labour_hours"])
                    <= operation.labour_hours
                )
            ),
            "elapsed_without_sufficient_evidence": unresolved_elapsed,
            "complete_and_reconciled": complete_reconciled,
            "material_evidence_state": material_evidence_state,
            "material_evidence_event_ids": evidence_ids,
            "material_evidence_reconciled": material_evidence_state == "supported",
            "inventory_reconciled": False,
            "capacity_released_automatically": False,
        }
        result.append(row)
        if unresolved_elapsed:
            elapsed_without_evidence.append(row)
        if complete_reconciled:
            complete_and_reconciled.append(row)
    return {
        "execution_run": run.name,
        "as_of": as_of.isoformat(),
        "recorded_release_is_date_only": True,
        "same_timestamp_ordering": "per-operation sequence",
        "execution_evidence_is_operational_only": True,
        "inventory_consumption_implemented": True,
        "operational_material_values_post_to_general_ledger": False,
        "manufacturing_cost_posting_implemented": False,
        "operations": result,
        "elapsed_operations_without_sufficient_evidence": elapsed_without_evidence,
        "operations_with_complete_reconciled_evidence": complete_and_reconciled,
    }
