"""Manufacturing material issue, custody, consumption and reconciliation."""

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ManufacturingExecutionRun,
    OutsourcedProcessingJob,
    ProductionMaterialEvent,
    ProductionMaterialRequirement,
    ProductionMaterialReservation,
    ProductionOperationMaterialEvidence,
    ProductionOperationExecutionEvent,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
)
from enterprisesim.inventory.models import (
    InventoryItem,
    InventoryLocation,
    InventoryMovement,
    InventoryReservation,
    InventoryReservationEvent,
    InventoryRun,
    InventoryWarehouse,
)
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.inventory.service import (
    _money,
    _quantity,
    issue_reserved_inventory_in_transaction,
    receive_inventory_in_transaction,
)

D = Decimal
ZERO = D(0)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _text(value: str | None, name: str, maximum: int, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    result = value.strip()
    if required and not result:
        raise ValueError(f"{name} is required")
    if len(result) > maximum:
        raise ValueError(f"{name} cannot exceed {maximum} characters")
    return result


def _inventory_return_key(idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    return f"MFG-MATERIAL-RETURN:{digest}"


def _lock_execution_run(session: Session, run_name: str) -> ManufacturingExecutionRun:
    if session.get_bind().dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == run_name,
    ).with_for_update())
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {run_name}")
    return run


def _load_order(
    session: Session,
    run: ManufacturingExecutionRun,
    order_reference: str,
) -> ProductionOrder:
    order = session.scalar(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
        ProductionOrder.reference == order_reference,
    ).with_for_update())
    if order is None:
        raise ValueError(f"production order not found in execution run: {order_reference}")
    revision = session.get(ExecutionPlanRevision, order.plan_revision_id)
    if revision is None or revision.execution_run_id != run.id:
        raise ValueError("production order has invalid planning revision lineage")
    return order


def _load_requirement(
    session: Session,
    order: ProductionOrder,
    requirement_sequence: int,
) -> tuple[ProductionMaterialRequirement, InventoryItem]:
    requirement = session.scalar(select(ProductionMaterialRequirement).where(
        ProductionMaterialRequirement.production_order_id == order.id,
        ProductionMaterialRequirement.sequence == requirement_sequence,
    ))
    if requirement is None:
        raise ValueError(f"production material requirement not found: {requirement_sequence}")
    if requirement.requirement_type not in {"raw_material", "purchased_component"}:
        raise ValueError("only frozen physical BOM requirements can be issued")
    item = session.get(InventoryItem, requirement.inventory_item_id)
    if (
        item is None
        or item.company_id != order_company_id(session, order)
        or item.source_type != "material"
        or item.material_id != requirement.material_id
        or item.category not in {"raw_materials", "purchased_components"}
        or item.unit != requirement.unit
        or requirement.facility_id != order.facility_id
    ):
        raise ValueError("frozen material requirement has an invalid inventory identity or unit")
    try:
        frozen = json.loads(order.frozen_bom_json)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("production order has invalid frozen BOM data") from error
    entries = frozen.get("requirements") if isinstance(frozen, dict) else None
    entry = next((
        row for row in entries or []
        if isinstance(row, dict) and row.get("sequence") == requirement.sequence
    ), None)
    if entry is None or (
        entry.get("bom_line_id") != requirement.bom_line_id
        or entry.get("material_id") != requirement.material_id
        or entry.get("inventory_item_id") != requirement.inventory_item_id
        or entry.get("requirement_type") != requirement.requirement_type
        or entry.get("material_code") != requirement.material_code
        or entry.get("unit") != requirement.unit
        or Decimal(str(entry.get("required_quantity"))) != requirement.required_quantity
    ):
        raise ValueError("production material requirement differs from its frozen BOM snapshot")
    operation_sequence = entry.get("operation_sequence")
    operation = None
    if operation_sequence is not None:
        from enterprisesim.execution.service import _production_operation_sequence

        order_sequence = _production_operation_sequence(
            session, order.product_id, operation_sequence,
        )
        operation = session.scalar(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id == order.id,
            ProductionOrderOperation.sequence == order_sequence,
        ))
        if operation is None or requirement.operation_id != operation.id:
            raise ValueError("frozen BOM operation allocation does not match the production order")
    elif requirement.operation_id is not None:
        raise ValueError("material requirement has an operation allocation absent from the frozen BOM")
    return requirement, item


def order_company_id(session: Session, order: ProductionOrder) -> int:
    run = session.get(ManufacturingExecutionRun, order.execution_run_id)
    if run is None:
        raise ValueError("manufacturing execution run is missing")
    return run.company_id


def _validate_effective_at(
    session: Session,
    order: ProductionOrder,
    effective_at: datetime,
) -> None:
    if effective_at.tzinfo is not None:
        raise ValueError("material effective timestamp must be timezone-naive")
    if effective_at > _utc_now_naive():
        raise ValueError("material evidence cannot be effective in the future")
    lifecycle = session.scalars(select(ProductionOrderEvent).where(
        ProductionOrderEvent.production_order_id == order.id,
        ProductionOrderEvent.event_date <= effective_at.date(),
    ).order_by(
        ProductionOrderEvent.event_date,
        ProductionOrderEvent.sequence,
    )).all()
    release_dates = [
        row.event_date for row in lifecycle if row.status == "released"
    ]
    cancellation_dates = [
        row.event_date for row in lifecycle if row.status == "cancelled"
    ]
    if not release_dates or effective_at.date() < release_dates[-1]:
        raise ValueError("material evidence is allowed only on or after production release")
    if cancellation_dates and cancellation_dates[-1] <= effective_at.date():
        raise ValueError("cancelled production orders cannot record material events")


def _reservation_link(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    requirement: ProductionMaterialRequirement,
) -> tuple[ProductionMaterialReservation, InventoryReservation]:
    links = session.scalars(select(ProductionMaterialReservation).where(
        ProductionMaterialReservation.execution_run_id == run.id,
        ProductionMaterialReservation.production_order_id == order.id,
        ProductionMaterialReservation.requirement_id == requirement.id,
    ).order_by(ProductionMaterialReservation.id)).all()
    if len(links) != 1:
        raise ValueError("production material requirement must have exactly one reservation link")
    link = links[0]
    reservation = session.get(InventoryReservation, link.inventory_reservation_id)
    if (
        reservation is None
        or reservation.run_id != run.inventory_run_id
        or reservation.item_id != requirement.inventory_item_id
        or reservation.facility_id != requirement.facility_id
        or reservation.location_id != link.location_id
        or reservation.reservation_key != link.reservation_key
        or reservation.source_reference != order.reference
        or link.inventory_item_id != requirement.inventory_item_id
        or link.facility_id != requirement.facility_id
    ):
        raise ValueError("production material reservation does not match its frozen requirement")
    return link, reservation


def _issue_events(
    session: Session,
    issue: ProductionMaterialEvent,
    as_of: datetime | None = None,
) -> list[ProductionMaterialEvent]:
    query = select(ProductionMaterialEvent).where(
        (ProductionMaterialEvent.id == issue.id)
        | (ProductionMaterialEvent.issue_event_id == issue.id),
    )
    if as_of is not None:
        query = query.where(ProductionMaterialEvent.effective_at <= as_of)
    return session.scalars(query.order_by(
        ProductionMaterialEvent.effective_at,
        ProductionMaterialEvent.sequence,
    )).all()


def _active_issue_events(
    events: list[ProductionMaterialEvent],
) -> list[ProductionMaterialEvent]:
    reversed_ids = {
        row.reverses_event_id for row in events
        if row.event_type == "reversal" and row.reverses_event_id is not None
    }
    return [
        row for row in events
        if row.event_type not in {"reversal"} and row.id not in reversed_ids
    ]


def validate_operation_material_support(
    session: Session,
    order: ProductionOrder,
    operation: ProductionOrderOperation,
    cumulative_operation_input: Decimal,
    effective_at: datetime,
    *,
    event_type: str,
    outsourced_job_id: int | None = None,
) -> dict[str, object]:
    """Validate newly recorded operation progress against explicit frozen BOM links."""
    requirements = session.scalars(select(ProductionMaterialRequirement).where(
        ProductionMaterialRequirement.production_order_id == order.id,
        ProductionMaterialRequirement.operation_id == operation.id,
        ProductionMaterialRequirement.requirement_type.in_(
            ("raw_material", "purchased_component"),
        ),
    ).order_by(ProductionMaterialRequirement.sequence)).all()
    if not requirements:
        return {
            "status": "not_allocated_by_frozen_bom",
            "material_event_ids": [],
        }
    if cumulative_operation_input > operation.input_quantity:
        raise ValueError("operation quantity exceeds frozen input and material allocation")
    if operation.outsourced:
        if event_type != "handoff" or outsourced_job_id is None:
            raise ValueError("outsourced material allocation requires linked operation handoff")
        requirement_event_type = "external_handoff"
    else:
        if event_type != "progress":
            return {
                "status": "not_applicable",
                "material_event_ids": [],
            }
        requirement_event_type = "consumed"

    evidence_ids: set[int] = set()
    for requirement in requirements:
        required_quantity = (
            requirement.required_quantity
            * cumulative_operation_input
            / operation.input_quantity
        )
        material_events = session.scalars(select(ProductionMaterialEvent).where(
            ProductionMaterialEvent.execution_run_id == order.execution_run_id,
            ProductionMaterialEvent.production_order_id == order.id,
            ProductionMaterialEvent.requirement_id == requirement.id,
            ProductionMaterialEvent.effective_at <= effective_at,
        ).order_by(
            ProductionMaterialEvent.effective_at,
            ProductionMaterialEvent.sequence,
        )).all()
        issues = [row for row in material_events if row.event_type == "issued"]
        supported_quantity = ZERO
        for issue in issues:
            stream = _issue_events(session, issue, effective_at)
            active_stream = _active_issue_events(stream)
            if requirement_event_type == "consumed":
                quantity = sum((
                    row.quantity for row in active_stream
                    if row.event_type == "consumed"
                ), ZERO)
                supporting = [
                    row for row in active_stream
                    if row.event_type == "consumed"
                ]
            else:
                quantity = _project_issue(issue, stream)["external_by_job"].get(
                    outsourced_job_id, ZERO,
                )
                supporting = [
                    row for row in active_stream
                    if row.event_type == "external_handoff"
                    and row.outsourced_job_id == outsourced_job_id
                ]
            supported_quantity += quantity
            evidence_ids.update(row.id for row in supporting)
        if supported_quantity < required_quantity:
            raise ValueError(
                f"operation material support is insufficient for "
                f"{requirement.material_code}: supported={supported_quantity}, "
                f"required={required_quantity} {requirement.unit}"
            )
    return {
        "status": "supported",
        "material_event_ids": sorted(evidence_ids),
    }


def _allocate_value(value: Decimal, available_quantity: Decimal, quantity: Decimal) -> Decimal:
    if quantity <= 0 or quantity > available_quantity:
        raise ValueError("material custody quantity is insufficient")
    if quantity == available_quantity:
        return value
    return _money(value * quantity / available_quantity)


def _project_issue(
    issue: ProductionMaterialEvent,
    events: list[ProductionMaterialEvent],
) -> dict[str, object]:
    active = _active_issue_events(events)
    internal_quantity = issue.quantity
    internal_value = issue.carrying_value_gbp
    rejected_quantity = ZERO
    rejected_value = ZERO
    external_quantity: dict[int, Decimal] = defaultdict(Decimal)
    external_value: dict[int, Decimal] = defaultdict(Decimal)
    consumed_quantity = ZERO
    consumed_value = ZERO
    returned_quantity = ZERO
    returned_value = ZERO
    external_returned_quantity = ZERO
    for row in active:
        if row.id == issue.id:
            continue
        quantity = row.quantity
        value = row.carrying_value_gbp
        if row.event_type == "consumed":
            internal_quantity -= quantity
            internal_value -= value
            consumed_quantity += quantity
            consumed_value += value
        elif row.event_type == "returned":
            internal_quantity -= quantity
            internal_value -= value
            returned_quantity += quantity
            returned_value += value
        elif row.event_type == "external_handoff":
            if row.outsourced_job_id is None:
                raise ValueError("external custody handoff has no processing job")
            internal_quantity -= quantity
            internal_value -= value
            external_quantity[row.outsourced_job_id] += quantity
            external_value[row.outsourced_job_id] += value
        elif row.event_type == "external_consumed":
            job_id = row.outsourced_job_id
            if job_id is None:
                raise ValueError("external consumption has no processing job")
            external_quantity[job_id] -= quantity
            external_value[job_id] -= value
            consumed_quantity += quantity
            consumed_value += value
        elif row.event_type == "external_return":
            job_id = row.outsourced_job_id
            if job_id is None:
                raise ValueError("external return has no processing job")
            external_quantity[job_id] -= quantity
            external_value[job_id] -= value
            external_returned_quantity += quantity
            if row.disposition == "accepted":
                internal_quantity += quantity
                internal_value += value
            elif row.disposition == "rejected":
                rejected_quantity += quantity
                rejected_value += value
        if row.event_type in {
            "consumed", "returned", "external_handoff", "external_consumed",
            "external_return",
        }:
            if (
                internal_quantity < 0 or internal_value < 0
                or rejected_quantity < 0 or rejected_value < 0
                or any(value < 0 for value in external_quantity.values())
                or any(value < 0 for value in external_value.values())
            ):
                raise ValueError("material custody events create a negative balance")
    external_total = sum(external_quantity.values(), ZERO)
    external_value_total = sum(external_value.values(), ZERO)
    difference = (
        issue.quantity
        - consumed_quantity
        - returned_quantity
        - internal_quantity
        - rejected_quantity
        - external_total
    )
    value_difference = (
        issue.carrying_value_gbp
        - consumed_value
        - returned_value
        - internal_value
        - rejected_value
        - external_value_total
    )
    return {
        "internal_quantity": internal_quantity,
        "internal_value_gbp": internal_value,
        "rejected_quantity": rejected_quantity,
        "rejected_value_gbp": rejected_value,
        "external_by_job": dict(external_quantity),
        "external_value_by_job": dict(external_value),
        "external_quantity": external_total,
        "external_value_gbp": external_value_total,
        "consumed_quantity": consumed_quantity,
        "consumed_value_gbp": consumed_value,
        "returned_quantity": returned_quantity,
        "returned_value_gbp": returned_value,
        "external_returned_quantity": external_returned_quantity,
        "quantity_difference": difference,
        "value_difference_gbp": value_difference,
    }


def _existing_material_event(
    session: Session,
    run: ManufacturingExecutionRun,
    idempotency_key: str,
) -> ProductionMaterialEvent | None:
    return session.scalar(select(ProductionMaterialEvent).where(
        ProductionMaterialEvent.execution_run_id == run.id,
        ProductionMaterialEvent.idempotency_key == idempotency_key,
    ))


def issue_production_material(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    requirement_sequence: int,
    quantity: Decimal,
    effective_at: datetime,
    idempotency_key: str,
    *,
    source_reference: str | None = None,
    reason: str,
) -> dict[str, object]:
    idempotency_key = _text(
        idempotency_key, "material event idempotency key", 96, required=True,
    )
    source_reference = _text(
        source_reference, "material evidence reference", 120, required=False,
    )
    reason = _text(reason, "material event reason", 300, required=True)
    assert idempotency_key is not None and reason is not None
    with session.begin():
        run = _lock_execution_run(session, execution_run_name)
        order = _load_order(session, run, order_reference)
        _validate_effective_at(session, order, effective_at)
        requirement, item = _load_requirement(
            session, order, requirement_sequence,
        )
        quantity = _quantity(item, quantity)
        previous = _existing_material_event(session, run, idempotency_key)
        if previous is not None:
            if (
                previous.event_type != "issued"
                or previous.production_order_id != order.id
                or previous.requirement_id != requirement.id
                or previous.quantity != quantity
                or previous.effective_at != effective_at
                or previous.source_reference != source_reference
                or previous.reason != reason
            ):
                raise ValueError("material event idempotency key was reused with different input")
            return {
                "material_event_id": previous.id,
                "inventory_movement_id": previous.inventory_movement_id,
                "idempotent_replay": True,
            }
        issues = session.scalars(select(ProductionMaterialEvent).where(
            ProductionMaterialEvent.execution_run_id == run.id,
            ProductionMaterialEvent.production_order_id == order.id,
            ProductionMaterialEvent.requirement_id == requirement.id,
            ProductionMaterialEvent.event_type == "issued",
            ProductionMaterialEvent.effective_at <= effective_at,
        )).all()
        if sum((row.quantity for row in issues), ZERO) + quantity > requirement.required_quantity:
            raise ValueError("material issue exceeds the frozen authorized requirement")
        _, reservation = _reservation_link(session, run, order, requirement)
        inventory_run = session.get(InventoryRun, run.inventory_run_id)
        if inventory_run is None:
            raise ValueError("execution inventory run is missing")
        inventory_movement_id, reservation_id = issue_reserved_inventory_in_transaction(
            session,
            inventory_run.run_key,
            item.item_code,
            requirement.facility_id,
            reservation.reservation_key,
            quantity,
            effective_at.date(),
            f"MFG-MAT:{idempotency_key}",
            reason,
        )
        movement = session.get(InventoryMovement, inventory_movement_id)
        if movement is None:
            raise ValueError("inventory issue movement was not persisted")
        event_row = ProductionMaterialEvent(
            execution_run_id=run.id,
            production_order_id=order.id,
            requirement_id=requirement.id,
            inventory_item_id=item.id,
            operation_id=requirement.operation_id,
            issue_event_id=None,
            inventory_movement_id=movement.id,
            inventory_reservation_id=reservation_id,
            sequence=1,
            event_type="issued",
            effective_at=effective_at,
            quantity=quantity,
            unit=item.unit,
            carrying_value_gbp=movement.carrying_value,
            source_reference=source_reference,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        session.add(event_row)
        session.flush()
        return {
            "material_event_id": event_row.id,
            "inventory_movement_id": movement.id,
            "quantity": str(quantity),
            "carrying_value_gbp": f"{movement.carrying_value:.2f}",
            "idempotent_replay": False,
        }


def _load_issue(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    issue_event_id: int,
) -> tuple[ProductionMaterialEvent, ProductionMaterialRequirement, InventoryItem]:
    issue = session.get(ProductionMaterialEvent, issue_event_id)
    if (
        issue is None or issue.event_type != "issued"
        or issue.execution_run_id != run.id or issue.production_order_id != order.id
    ):
        raise ValueError("material issue event does not belong to this released production order")
    saved_requirement = session.get(
        ProductionMaterialRequirement, issue.requirement_id,
    )
    if saved_requirement is None:
        raise ValueError("material issue references a missing frozen requirement")
    requirement, item = _load_requirement(
        session, order, saved_requirement.sequence,
    )
    if issue.inventory_item_id != item.id or issue.unit != item.unit:
        raise ValueError("material issue identity or unit differs from its frozen requirement")
    return issue, requirement, item


def _latest_event(
    session: Session,
    issue: ProductionMaterialEvent,
) -> ProductionMaterialEvent:
    rows = _issue_events(session, issue)
    return rows[-1]


def _job_for_requirement(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    requirement: ProductionMaterialRequirement,
    reference: str | None,
) -> OutsourcedProcessingJob:
    if requirement.operation_id is None:
        raise ValueError(
            "external custody requires a frozen BOM allocation to an outsourced operation"
        )
    operation = session.get(ProductionOrderOperation, requirement.operation_id)
    if operation is None or not operation.outsourced:
        raise ValueError("external custody material is not allocated to an outsourced operation")
    job = session.scalar(select(OutsourcedProcessingJob).where(
        OutsourcedProcessingJob.execution_run_id == run.id,
        OutsourcedProcessingJob.production_order_id == order.id,
        OutsourcedProcessingJob.operation_id == operation.id,
        OutsourcedProcessingJob.external_reference == reference,
    ))
    if job is None:
        raise ValueError("external custody requires a matching registered processing job")
    return job


def _append_event(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    issue: ProductionMaterialEvent,
    requirement: ProductionMaterialRequirement,
    item: InventoryItem,
    event_type: str,
    quantity: Decimal,
    effective_at: datetime,
    idempotency_key: str,
    *,
    disposition: str | None,
    source_reference: str | None,
    reason: str,
    job: OutsourcedProcessingJob | None = None,
    inventory_movement_id: int | None = None,
    reverses_event_id: int | None = None,
    carrying_value_gbp: Decimal,
) -> ProductionMaterialEvent:
    last = _latest_event(session, issue)
    if effective_at < last.effective_at:
        raise ValueError("material events for an issue must be entered chronologically")
    row = ProductionMaterialEvent(
        execution_run_id=run.id,
        production_order_id=order.id,
        requirement_id=requirement.id,
        inventory_item_id=item.id,
        operation_id=requirement.operation_id,
        outsourced_job_id=None if job is None else job.id,
        issue_event_id=issue.id,
        inventory_movement_id=inventory_movement_id,
        inventory_reservation_id=issue.inventory_reservation_id,
        sequence=last.sequence + 1,
        event_type=event_type,
        effective_at=effective_at,
        quantity=quantity,
        unit=item.unit,
        carrying_value_gbp=carrying_value_gbp,
        disposition=disposition,
        source_reference=source_reference,
        idempotency_key=idempotency_key,
        reason=reason,
        reverses_event_id=reverses_event_id,
    )
    session.add(row)
    session.flush()
    return row


def record_production_material_event(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    issue_event_id: int,
    event_type: str,
    quantity: Decimal,
    effective_at: datetime,
    idempotency_key: str,
    *,
    disposition: str | None = None,
    outsourced_job_reference: str | None = None,
    quarantine_location_code: str | None = None,
    source_reference: str | None = None,
    reason: str,
) -> dict[str, object]:
    supported = {
        "consumed", "returned", "external_handoff",
        "external_return", "external_consumed",
    }
    if event_type not in supported:
        raise ValueError(f"unsupported production material event type: {event_type}")
    idempotency_key = _text(
        idempotency_key, "material event idempotency key", 120, required=True,
    )
    source_reference = _text(
        source_reference, "material evidence reference", 120, required=False,
    )
    reason = _text(reason, "material event reason", 300, required=True)
    outsourced_job_reference = _text(
        outsourced_job_reference, "outsourced job reference", 120, required=False,
    )
    quarantine_location_code = _text(
        quarantine_location_code, "quarantine location", 40, required=False,
    )
    assert idempotency_key is not None and reason is not None
    if disposition is not None and disposition not in {
        "serviceable", "quarantined", "accepted", "rejected",
    }:
        raise ValueError("unsupported material disposition")
    if event_type == "returned" and disposition not in {"serviceable", "quarantined"}:
        raise ValueError("material return requires serviceable or quarantined disposition")
    if event_type == "external_return" and disposition not in {"accepted", "rejected"}:
        raise ValueError("external material return requires accepted or rejected disposition")
    if event_type not in {"returned", "external_return"} and disposition is not None:
        raise ValueError("material disposition is valid only for a material return")
    if event_type in {"external_handoff", "external_return", "external_consumed"}:
        if outsourced_job_reference is None:
            raise ValueError("external material event requires an outsourced job reference")
    elif outsourced_job_reference is not None:
        raise ValueError("outsourced job reference is valid only for external material events")
    with session.begin():
        run = _lock_execution_run(session, execution_run_name)
        order = _load_order(session, run, order_reference)
        _validate_effective_at(session, order, effective_at)
        issue, requirement, item = _load_issue(
            session, run, order, issue_event_id,
        )
        quantity = _quantity(item, quantity)
        job = None
        if event_type in {"external_handoff", "external_return", "external_consumed"}:
            job = _job_for_requirement(
                session, run, order, requirement, outsourced_job_reference,
            )
        existing = _existing_material_event(session, run, idempotency_key)
        if existing is not None:
            if (
                existing.event_type != event_type
                or existing.issue_event_id != issue.id
                or existing.quantity != quantity
                or existing.effective_at != effective_at
                or existing.disposition != disposition
                or existing.outsourced_job_id != (None if job is None else job.id)
                or existing.source_reference != source_reference
                or existing.reason != reason
            ):
                raise ValueError("material event idempotency key was reused with different input")
            return {
                "material_event_id": existing.id,
                "inventory_movement_id": existing.inventory_movement_id,
                "idempotent_replay": True,
            }
        events = _issue_events(session, issue, effective_at)
        state = _project_issue(issue, events)
        movement_id = None
        movement_value = ZERO
        if event_type in {"consumed", "returned", "external_handoff"}:
            available_quantity = state["internal_quantity"]
            available_value = state["internal_value_gbp"]
            if quantity > available_quantity:
                raise ValueError("material event exceeds unconsumed internal custody")
            movement_value = _allocate_value(
                available_value, available_quantity, quantity,
            )
            if event_type == "returned":
                inventory_run = session.get(InventoryRun, run.inventory_run_id)
                reservation = session.get(
                    InventoryReservation, issue.inventory_reservation_id,
                )
                if inventory_run is None or reservation is None:
                    raise ValueError("material return inventory lineage is missing")
                source_location = session.get(
                    InventoryLocation, reservation.location_id,
                )
                if source_location is None:
                    raise ValueError("material return source location is missing")
                location_code = source_location.code
                if disposition == "quarantined":
                    if quarantine_location_code is None:
                        raise ValueError(
                            "non-serviceable material return requires a quarantine location"
                        )
                    quarantine = session.scalar(select(InventoryLocation).join(
                        InventoryWarehouse,
                        InventoryWarehouse.id == InventoryLocation.warehouse_id,
                    ).where(
                        InventoryLocation.code == quarantine_location_code,
                        InventoryLocation.location_type == "quality_quarantine",
                        InventoryWarehouse.facility_id == requirement.facility_id,
                        InventoryWarehouse.company_id == run.company_id,
                    ))
                    if quarantine is None:
                        raise ValueError("quarantine location is invalid for this production facility")
                    location_code = quarantine.code
                movement_id = receive_inventory_in_transaction(
                    session,
                    inventory_run.run_key,
                    item.item_code,
                    requirement.facility_id,
                    location_code,
                    quantity,
                    ZERO,
                    effective_at.date(),
                    _inventory_return_key(idempotency_key),
                    reason,
                    carrying_value_gbp=movement_value,
                )
        elif event_type in {"external_return", "external_consumed"}:
            assert job is not None
            external_available = state["external_by_job"].get(job.id, ZERO)
            external_value = state["external_value_by_job"].get(job.id, ZERO)
            if quantity > external_available:
                raise ValueError("external material event exceeds custody at this processor")
            movement_value = _allocate_value(
                external_value, external_available, quantity,
            )
        elif event_type == "external_handoff":
            if job is None:
                raise ValueError("external material handoff requires a processing job")

        row = _append_event(
            session, run, order, issue, requirement, item, event_type, quantity,
            effective_at, idempotency_key,
            disposition=disposition,
            source_reference=source_reference,
            reason=reason,
            job=job,
            inventory_movement_id=movement_id,
            carrying_value_gbp=movement_value,
        )
        return {
            "material_event_id": row.id,
            "inventory_movement_id": movement_id,
            "quantity": str(quantity),
            "carrying_value_gbp": f"{movement_value:.2f}",
            "idempotent_replay": False,
        }


def reverse_production_material_event(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    material_event_id: int,
    effective_at: datetime,
    idempotency_key: str,
    reason: str,
    *,
    source_reference: str | None = None,
) -> dict[str, object]:
    idempotency_key = _text(
        idempotency_key, "material event idempotency key", 120, required=True,
    )
    reason = _text(reason, "material reversal reason", 300, required=True)
    source_reference = _text(
        source_reference, "material evidence reference", 120, required=False,
    )
    assert idempotency_key is not None and reason is not None
    assert reason is not None
    with session.begin():
        run = _lock_execution_run(session, execution_run_name)
        order = _load_order(session, run, order_reference)
        _validate_effective_at(session, order, effective_at)
        target = session.get(ProductionMaterialEvent, material_event_id)
        if (
            target is None or target.execution_run_id != run.id
            or target.production_order_id != order.id
        ):
            raise ValueError("material event to reverse is outside this production order")
        if target.event_type in {"issued", "returned", "reversal"}:
            raise ValueError(
                "physical issue and return movements require a separate inventory correction"
            )
        issue = session.get(
            ProductionMaterialEvent, target.issue_event_id,
        )
        if issue is None or issue.event_type != "issued":
            raise ValueError("material event has no valid originating issue")
        issue_requirement = session.get(
            ProductionMaterialRequirement, issue.requirement_id,
        )
        if issue_requirement is None:
            raise ValueError("material issue references a missing frozen requirement")
        requirement, item = _load_requirement(
            session, order, issue_requirement.sequence,
        )
        existing = _existing_material_event(session, run, idempotency_key)
        if existing is not None:
            if (
                existing.event_type != "reversal"
                or existing.reverses_event_id != target.id
                or existing.effective_at != effective_at
                or existing.source_reference != source_reference
                or existing.reason != reason
            ):
                raise ValueError("material event idempotency key was reused with different input")
            return {
                "material_event_id": existing.id,
                "reverses_event_id": target.id,
                "idempotent_replay": True,
            }
        latest = _latest_event(session, issue)
        if latest.id != target.id:
            raise ValueError("only the latest material custody event can be reversed")
        if session.scalar(select(ProductionMaterialEvent.id).where(
            ProductionMaterialEvent.reverses_event_id == target.id,
        )) is not None:
            raise ValueError("material event has already been reversed")
        execution_links = session.scalars(select(
            ProductionOperationExecutionEvent,
        ).join(
            ProductionOperationMaterialEvidence,
            ProductionOperationMaterialEvidence.execution_event_id
            == ProductionOperationExecutionEvent.id,
        ).where(
            ProductionOperationMaterialEvidence.material_event_id == target.id,
        )).all()
        if execution_links:
            linked_ids = [row.id for row in execution_links]
            active_reversals = set(session.scalars(select(
                ProductionOperationExecutionEvent.reverses_event_id,
            ).where(
                ProductionOperationExecutionEvent.reverses_event_id.in_(linked_ids),
                ProductionOperationExecutionEvent.effective_at <= effective_at,
            )))
            if any(row.id not in active_reversals for row in execution_links):
                raise ValueError(
                    "operation evidence depends on this material event; reverse it first"
                )
        row = _append_event(
            session, run, order, issue, requirement, item,
            "reversal", target.quantity, effective_at, idempotency_key,
            disposition=target.disposition,
            source_reference=source_reference,
            reason=reason,
            job=(
                None if target.outsourced_job_id is None
                else session.get(OutsourcedProcessingJob, target.outsourced_job_id)
            ),
            reverses_event_id=target.id,
            carrying_value_gbp=target.carrying_value_gbp,
        )
        return {
            "material_event_id": row.id,
            "reverses_event_id": target.id,
            "idempotent_replay": False,
        }


def _active_reservation_quantity(
    session: Session,
    reservation_id: int,
    as_of: date,
) -> tuple[Decimal, Decimal]:
    events = session.scalars(select(InventoryReservationEvent).where(
        InventoryReservationEvent.reservation_id == reservation_id,
        InventoryReservationEvent.effective_date <= as_of,
    ).order_by(
        InventoryReservationEvent.effective_date,
        InventoryReservationEvent.id,
    )).all()
    reserved = sum(
        (row.quantity for row in events if row.action == "reserve"), ZERO,
    )
    active = sum(
        (row.quantity if row.action == "reserve" else -row.quantity for row in events),
        ZERO,
    )
    return reserved, active


def _material_rows(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    as_of: date,
) -> list[dict[str, object]]:
    cutoff = datetime.combine(as_of, time.max)
    requirements = session.scalars(select(ProductionMaterialRequirement).where(
        ProductionMaterialRequirement.production_order_id == order.id,
        ProductionMaterialRequirement.requirement_type.in_(
            ("raw_material", "purchased_component"),
        ),
    ).order_by(
        ProductionMaterialRequirement.inventory_item_id,
        ProductionMaterialRequirement.sequence,
    )).all()
    grouped: dict[int, dict[str, object]] = {}
    for requirement in requirements:
        item = session.get(InventoryItem, requirement.inventory_item_id)
        if item is None:
            raise ValueError("production material requirement inventory item is missing")
        row = grouped.setdefault(item.id, {
            "inventory_item_id": item.id,
            "item_code": item.item_code,
            "unit": item.unit,
            "facility_id": requirement.facility_id,
            "authorized_requirement_quantity": ZERO,
            "original_reserved_quantity": ZERO,
            "outstanding_reservation_quantity": ZERO,
            "issued_quantity": ZERO,
            "returned_quantity": ZERO,
            "external_returned_quantity": ZERO,
            "net_issued_quantity": ZERO,
            "consumed_quantity": ZERO,
            "internal_custody_quantity": ZERO,
            "external_custody_quantity": ZERO,
            "rejected_or_quarantined_quantity": ZERO,
            "original_issue_value_gbp": ZERO,
            "returned_value_gbp": ZERO,
            "net_issued_value_gbp": ZERO,
            "internal_custody_value_gbp": ZERO,
            "external_custody_value_gbp": ZERO,
            "consumed_value_gbp": ZERO,
            "unresolved_discrepancies": [],
            "unresolved_transformations": [],
            "requirements": [],
        })
        operation = (
            None if requirement.operation_id is None else session.get(
                ProductionOrderOperation, requirement.operation_id,
            )
        )
        row["authorized_requirement_quantity"] += requirement.required_quantity
        row["requirements"].append({
            "requirement_id": requirement.id,
            "sequence": requirement.sequence,
            "authorized_quantity": str(requirement.required_quantity),
            "operation_id": requirement.operation_id,
            "operation_sequence": None if operation is None else operation.sequence,
        })
        if operation is not None and operation.outsourced:
            accepted_output = session.scalar(select(
                ProductionOperationExecutionEvent.id,
            ).where(
                ProductionOperationExecutionEvent.operation_id == operation.id,
                ProductionOperationExecutionEvent.event_type == "quality_disposition",
                ProductionOperationExecutionEvent.quality_disposition == "accepted",
                ProductionOperationExecutionEvent.effective_at <= cutoff,
            ).limit(1))
            if accepted_output is not None:
                row["unresolved_transformations"].append(
                    f"outsourced operation {operation.sequence} has accepted output, "
                    "but raw material input is not transformed into finished-goods inventory"
                )
        links = session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.execution_run_id == run.id,
            ProductionMaterialReservation.requirement_id == requirement.id,
        )).all()
        for link in links:
            row["original_reserved_quantity"] += link.reserved_quantity
            reservation = session.get(
                InventoryReservation, link.inventory_reservation_id,
            )
            if reservation is None:
                row["unresolved_discrepancies"].append(
                    "production reservation link has no inventory reservation",
                )
                continue
            _, active = _active_reservation_quantity(
                session, reservation.id, as_of,
            )
            row["outstanding_reservation_quantity"] += active
        events = session.scalars(select(ProductionMaterialEvent).where(
            ProductionMaterialEvent.execution_run_id == run.id,
            ProductionMaterialEvent.production_order_id == order.id,
            ProductionMaterialEvent.requirement_id == requirement.id,
            ProductionMaterialEvent.effective_at <= cutoff,
        ).order_by(
            ProductionMaterialEvent.effective_at,
            ProductionMaterialEvent.sequence,
        )).all()
        issued_rows = [event for event in events if event.event_type == "issued"]
        row["issued_quantity"] += sum(
            (event.quantity for event in issued_rows), ZERO,
        )
        row["original_issue_value_gbp"] += sum(
            (event.carrying_value_gbp for event in issued_rows), ZERO,
        )
        for issue in issued_rows:
            issue_events = _issue_events(session, issue, cutoff)
            state = _project_issue(issue, issue_events)
            row["returned_quantity"] += state["returned_quantity"]
            row["external_returned_quantity"] += state["external_returned_quantity"]
            row["consumed_quantity"] += state["consumed_quantity"]
            row["internal_custody_quantity"] += (
                state["internal_quantity"] + state["rejected_quantity"]
            )
            row["external_custody_quantity"] += state["external_quantity"]
            row["rejected_or_quarantined_quantity"] += (
                state["rejected_quantity"]
                + sum(
                    (
                        event.quantity for event in _active_issue_events(issue_events)
                        if event.event_type == "returned"
                        and event.disposition == "quarantined"
                    ),
                    ZERO,
                )
            )
            row["returned_value_gbp"] += state["returned_value_gbp"]
            row["net_issued_value_gbp"] += (
                issue.carrying_value_gbp - state["returned_value_gbp"]
            )
            row["internal_custody_value_gbp"] += (
                state["internal_value_gbp"] + state["rejected_value_gbp"]
            )
            row["external_custody_value_gbp"] += state["external_value_gbp"]
            row["consumed_value_gbp"] += state["consumed_value_gbp"]
            if (
                state["quantity_difference"] != 0
                or state["value_difference_gbp"] != 0
            ):
                row["unresolved_discrepancies"].append(
                    f"issue event {issue.id} does not conserve quantity or value",
                )
            movement = session.get(
                InventoryMovement, issue.inventory_movement_id,
            )
            if movement is None or movement.carrying_value != issue.carrying_value_gbp:
                row["unresolved_discrepancies"].append(
                    f"issue event {issue.id} has missing or inconsistent inventory valuation",
                )
        row["net_issued_quantity"] += (
            sum((event.quantity for event in issued_rows), ZERO)
            - sum(
                (
                    event.quantity for event in events
                    if event.event_type == "returned"
                ),
                ZERO,
            )
        )
    return list(grouped.values())


def manufacturing_material_reconciliation_report(
    session: Session,
    execution_run_name: str,
    as_of: date,
    *,
    order_reference: str | None = None,
) -> dict[str, object]:
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == execution_run_name,
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
    if as_of < run.as_of_date or as_of > run.horizon_date:
        raise ValueError("material report date is outside the execution run")
    query = select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
    )
    if order_reference is not None:
        query = query.where(ProductionOrder.reference == order_reference)
    orders = session.scalars(query.order_by(ProductionOrder.reference)).all()
    if order_reference is not None and not orders:
        raise ValueError(f"production order not found in execution run: {order_reference}")
    result = []
    for order in orders:
        rows = _material_rows(session, run, order, as_of)
        for row in rows:
            row["authorized_unissued_quantity"] = (
                row["authorized_requirement_quantity"] - row["issued_quantity"]
            )
            row["uncommitted_store_reservation_quantity"] = (
                row["outstanding_reservation_quantity"]
            )
            row["order_reference"] = order.reference
            for key, value in list(row.items()):
                if isinstance(value, Decimal):
                    row[key] = str(value)
            row["original_issue_value_gbp"] = f"{Decimal(row['original_issue_value_gbp']):.2f}"
            row["returned_value_gbp"] = f"{Decimal(row['returned_value_gbp']):.2f}"
            row["net_issued_value_gbp"] = f"{Decimal(row['net_issued_value_gbp']):.2f}"
            row["internal_custody_value_gbp"] = f"{Decimal(row['internal_custody_value_gbp']):.2f}"
            row["external_custody_value_gbp"] = f"{Decimal(row['external_custody_value_gbp']):.2f}"
            row["consumed_value_gbp"] = f"{Decimal(row['consumed_value_gbp']):.2f}"
            result.append(row)
    return {
        "execution_run": run.name,
        "inventory_run_key": session.get(InventoryRun, run.inventory_run_id).run_key,
        "as_of": as_of.isoformat(),
        "return_reservation_policy": (
            "serviceable material returns become unreserved physical stock; "
            "the original production reservation is not restored"
        ),
        "operational_material_values_are_not_general_ledger_postings": True,
        "outsourced_output_transformation": (
            "not implemented; accepted operation output cannot be reconciled to raw "
            "material input or finished-goods inventory"
        ),
        "unresolved_transformation_count": sum(
            len(row["unresolved_transformations"]) for row in result
        ),
        "rows": result,
    }


def validate_manufacturing_materials(
    session: Session,
    execution_run_name: str,
    as_of: date,
) -> dict[str, object]:
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == execution_run_name,
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
    issues: list[dict[str, str]] = []

    def report(code: str, message: str, order: str) -> None:
        issues.append({
            "code": code,
            "message": message,
            "production_order": order,
        })

    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
    ).order_by(ProductionOrder.reference)).all()
    for order in orders:
        try:
            rows = _material_rows(session, run, order, as_of)
        except ValueError as error:
            report("material_projection_invalid", str(error), order.reference)
            continue
        for row in rows:
            for discrepancy in row["unresolved_discrepancies"]:
                report("material_conservation_or_valuation", discrepancy, order.reference)
            item_id = row["inventory_item_id"]
            requirements = session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.inventory_item_id == item_id,
            )).all()
            for requirement in requirements:
                events = session.scalars(select(ProductionMaterialEvent).where(
                    ProductionMaterialEvent.execution_run_id == run.id,
                    ProductionMaterialEvent.production_order_id == order.id,
                    ProductionMaterialEvent.requirement_id == requirement.id,
                    ProductionMaterialEvent.effective_at <= datetime.combine(as_of, time.max),
                ).order_by(ProductionMaterialEvent.effective_at, ProductionMaterialEvent.sequence)).all()
                issues_by_id = {
                    event.id: event for event in events if event.event_type == "issued"
                }
                for event in events:
                    if event.event_type == "issued":
                        movement = session.get(
                            InventoryMovement, event.inventory_movement_id,
                        )
                        reservation = session.get(
                            InventoryReservation, event.inventory_reservation_id,
                        )
                        if (
                            movement is None or movement.movement_type != "issue"
                            or movement.run_id != run.inventory_run_id
                            or movement.item_id != event.inventory_item_id
                            or movement.facility_id != requirement.facility_id
                            or movement.quantity != event.quantity
                            or movement.effective_date != event.effective_at.date()
                            or movement.carrying_value != event.carrying_value_gbp
                            or reservation is None
                        ):
                            report(
                                "issue_movement_mismatch",
                                f"material issue event {event.id} does not match physical inventory history",
                                order.reference,
                            )
                        else:
                            release = session.scalar(select(InventoryReservationEvent).where(
                                InventoryReservationEvent.reservation_id == reservation.id,
                                InventoryReservationEvent.idempotency_key
                                == f"MFG-ISSUE-REL:{movement.idempotency_key}",
                            ))
                            if (
                                release is None or release.action != "release"
                                or release.quantity != event.quantity
                                or release.effective_date != event.effective_at.date()
                            ):
                                report(
                                    "issue_reservation_mismatch",
                                    f"material issue event {event.id} has no matching reservation release",
                                    order.reference,
                                )
                    else:
                        issue = issues_by_id.get(event.issue_event_id)
                        if (
                            issue is None or event.requirement_id != issue.requirement_id
                            or event.inventory_item_id != issue.inventory_item_id
                            or event.unit != issue.unit
                        ):
                            report(
                                "custody_issue_lineage_mismatch",
                                f"material custody event {event.id} has invalid originating issue",
                                order.reference,
                            )
                        if event.inventory_movement_id is not None:
                            movement = session.get(
                                InventoryMovement, event.inventory_movement_id,
                            )
                            if (
                                movement is None or movement.movement_type != "receipt"
                                or movement.item_id != event.inventory_item_id
                                or movement.quantity != event.quantity
                                or movement.carrying_value != event.carrying_value_gbp
                            ):
                                report(
                                    "return_movement_mismatch",
                                    f"material return event {event.id} does not match its inventory receipt",
                                    order.reference,
                                )
                    if event.outsourced_job_id is not None:
                        job = session.get(
                            OutsourcedProcessingJob, event.outsourced_job_id,
                        )
                        if (
                            job is None or job.execution_run_id != run.id
                            or job.production_order_id != order.id
                            or job.operation_id != event.operation_id
                        ):
                            report(
                                "external_job_lineage_mismatch",
                                f"material event {event.id} has invalid outsourced job lineage",
                                order.reference,
                            )
                if Decimal(str(row["outstanding_reservation_quantity"])) < 0:
                    report(
                        "negative_material_reservation",
                        f"requirement {requirement.sequence} has a negative active reservation",
                        order.reference,
                    )
    try:
        inventory_snapshot(
            session,
            session.get(InventoryRun, run.inventory_run_id).run_key,
            as_of,
        )
    except ValueError as error:
        report("inventory_snapshot_invalid", str(error), "")
    return {
        "execution_run": run.name,
        "as_of": as_of.isoformat(),
        "valid": not issues,
        "violation_count": len(issues),
        "violations": issues,
        "accounting_boundary": (
            "material custody values are operational subledger values and are not posted "
            "to the general ledger"
        ),
    }
