"""Dated production-order creation, physical material reservation and release."""

import csv
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from enterprisesim.execution.capacity import capacity_commitment_snapshot
from enterprisesim.execution.capabilities import revised_release_capability

from enterprisesim.commercial.credit_models import CreditDecision, CreditManualOverride, CreditRun
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.event_models import CustomerStateProjection
from enterprisesim.commercial.order_models import (
    OrderRun,
    SalesOrder,
    SalesOrderCancellation,
    SalesOrderEvent,
    SalesOrderLine,
)
from enterprisesim.execution.config import (
    ExecutionConfig,
    canonical_execution_config,
    load_execution_config,
)
from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ExecutionPlanRevisionEvent,
    ManufacturingExecutionRun,
    ProductionMaterialEvent,
    ProductionMaterialRequirement,
    ProductionMaterialReservation,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOperationExecutionEvent,
    ProductionOrderOperation,
    ProductionOrderPegging,
    ProductionReleaseAudit,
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
    release_inventory_reservation_in_transaction,
    reserve_inventory_in_transaction,
)
from enterprisesim.manufacturing.activation_models import ManufacturingRevision
from enterprisesim.manufacturing.active import Snapshot, digest, master_fingerprint
from enterprisesim.manufacturing.models import (
    BomLine,
    BomVersion,
    Material,
    ProductProfile,
    RoutingOperation,
    WorkCentre,
)
from enterprisesim.models import Company
from enterprisesim.mrp.models import MRPCommitmentSnapshot, MRPOrderLine, MRPRun
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.scheduling.models import (
    ScheduleBatch,
    ScheduleBatchOrderLine,
    ScheduleOperation,
    SchedulingRun,
)
from enterprisesim.scheduling.service import validate_schedule

D = Decimal
ZERO = D(0)
POLICY_ORDER = {
    "critical": 0,
    "high": 1,
    "normal": 2,
    "low": 3,
}
PHYSICAL_REQUIREMENT_TYPES = {"raw_material", "purchased_component"}


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _execution_run(session: Session, name: str) -> ManufacturingExecutionRun:
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == name
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {name}")
    return run


def _execution_revisions(
    session: Session, run: ManufacturingExecutionRun,
) -> list[ExecutionPlanRevision]:
    revisions = session.scalars(select(ExecutionPlanRevision).where(
        ExecutionPlanRevision.execution_run_id == run.id,
    ).order_by(ExecutionPlanRevision.revision_number)).all()
    if not revisions:
        raise ValueError("execution run has no plan revisions")
    first = revisions[0]
    if (
        first.revision_number != 1 or first.predecessor_revision_id is not None
        or first.mrp_run_id != run.mrp_run_id
        or first.scheduling_run_id != run.scheduling_run_id
        or first.effective_date != run.as_of_date or first.input_hash != run.input_hash
    ):
        raise ValueError("initial plan revision does not match execution run lineage")
    for previous, current in zip(revisions, revisions[1:]):
        if (
            current.revision_number != previous.revision_number + 1
            or current.predecessor_revision_id != previous.id
            or current.effective_date <= previous.effective_date
        ):
            raise ValueError("execution plan revision chain is invalid")
    return revisions


def _latest_plan_revision(
    session: Session, run: ManufacturingExecutionRun,
) -> ExecutionPlanRevision:
    revisions = _execution_revisions(session, run)
    events = session.scalars(select(ExecutionPlanRevisionEvent).where(
        ExecutionPlanRevisionEvent.execution_run_id == run.id,
    ).order_by(
        ExecutionPlanRevisionEvent.event_date.desc(),
        ExecutionPlanRevisionEvent.sequence.desc(),
    ).limit(1)).all()
    if len(events) != 1 or events[0].status != "active":
        raise ValueError("execution run does not have one active latest plan revision")
    active = session.get(ExecutionPlanRevision, events[0].plan_revision_id)
    if active is None or active.id != revisions[-1].id:
        raise ValueError("latest active plan revision does not match revision lineage")
    return active


def _active_plan_revision_at(
    session: Session, run: ManufacturingExecutionRun, as_of: date,
) -> ExecutionPlanRevision:
    events = session.scalars(select(ExecutionPlanRevisionEvent).where(
        ExecutionPlanRevisionEvent.execution_run_id == run.id,
        ExecutionPlanRevisionEvent.event_date <= as_of,
    ).order_by(
        ExecutionPlanRevisionEvent.event_date,
        ExecutionPlanRevisionEvent.sequence,
    )).all()
    if not events or events[-1].status != "active":
        raise ValueError("execution run has no active plan revision as of the requested date")
    revision = session.get(ExecutionPlanRevision, events[-1].plan_revision_id)
    if revision is None:
        raise ValueError("active execution plan revision is missing")
    return revision


def _revision_input_hash(
    execution_run_id: int,
    revision_number: int,
    predecessor_revision_id: int,
    mrp: MRPRun,
    schedule: SchedulingRun,
    effective_date: date,
    commitment_snapshot: dict[str, object],
    capacity_snapshot_hash: str,
) -> str:
    return _sha({
        "execution_run_id": execution_run_id,
        "revision_number": revision_number,
        "predecessor_revision_id": predecessor_revision_id,
        "mrp_run_id": mrp.id,
        "mrp_input_hash": mrp.input_hash,
        "scheduling_run_id": schedule.id,
        "schedule_input_hash": schedule.input_hash,
        "effective_date": effective_date,
        "commitment_snapshot": commitment_snapshot,
        "capacity_snapshot_hash": capacity_snapshot_hash,
    })


def _lock_sales_order_lineage(
    session: Session,
    sales_order_run_id: int,
    order_ids: list[int] | None = None,
) -> None:
    orders_query = select(SalesOrder).where(
        SalesOrder.run_id == sales_order_run_id,
    ).order_by(SalesOrder.id)
    if order_ids is not None:
        if not order_ids:
            return
        orders_query = orders_query.where(SalesOrder.id.in_(order_ids))
    orders = session.scalars(orders_query.with_for_update()).all()
    locked_order_ids = [order.id for order in orders]
    if locked_order_ids:
        session.scalars(select(SalesOrderLine).where(
            SalesOrderLine.order_id.in_(locked_order_ids),
        ).order_by(SalesOrderLine.id).with_for_update()).all()


def _validate_revision_commercial_snapshot(
    session: Session,
    run: ManufacturingExecutionRun,
    mrp: MRPRun,
    effective_date: date,
) -> None:
    """Rebuild dated commercial demand and credit facts independently of the MRP rows."""
    from enterprisesim.mrp.service import _line_and_order_population

    order_run = session.get(OrderRun, mrp.order_run_id)
    credit_run = session.get(CreditRun, mrp.credit_run_id)
    company_run = session.get(CompanySimulationRun, run.company_simulation_run_id)
    if order_run is None or credit_run is None or company_run is None:
        raise ValueError("revision MRP commercial source is missing")

    current_rows, _, _ = _line_and_order_population(
        session, order_run, credit_run, effective_date, mrp.horizon_date, company_run,
    )
    current_by_line = {
        row["line"].id: (
            row["order"].id,
            row["status"],
            row["credit_status"],
            row["outstanding"],
            row["need_date"],
        )
        for row in current_rows
    }
    persisted_lines = session.scalars(select(MRPOrderLine).where(
        MRPOrderLine.mrp_run_id == mrp.id,
    ).order_by(MRPOrderLine.order_line_id)).all()
    persisted_by_line = {
        row.order_line_id: (
            row.order_id,
            row.eligibility,
            row.credit_status,
            row.outstanding_quantity,
            row.need_date,
        )
        for row in persisted_lines
    }
    if current_by_line != persisted_by_line:
        raise ValueError("revision MRP commercial commitment snapshot is stale")
def _reject_unresolved_elapsed_capacity(snapshot: dict[str, object]) -> None:
    unresolved = snapshot["unresolved_elapsed_commitments"]
    if unresolved:
        first = unresolved[0]
        raise ValueError(
            "revision transition blocked by unresolved elapsed released capacity "
            f"for production order {first['production_order_reference']} "
            f"({len(unresolved)} operation segments)"
        )


def _append_revision_event(
    session: Session,
    run: ManufacturingExecutionRun,
    revision: ExecutionPlanRevision,
    event_date: date,
    status: str,
    reason_code: str,
) -> ExecutionPlanRevisionEvent:
    latest_sequence = session.scalar(select(func.max(
        ExecutionPlanRevisionEvent.sequence
    )).where(ExecutionPlanRevisionEvent.execution_run_id == run.id)) or 0
    event = ExecutionPlanRevisionEvent(
        execution_run_id=run.id,
        plan_revision_id=revision.id,
        event_date=event_date,
        sequence=latest_sequence + 1,
        status=status,
        reason_code=reason_code,
    )
    session.add(event)
    session.flush()
    return event


def _revision_source_facts(
    session: Session,
    run: ManufacturingExecutionRun,
    mrp: MRPRun,
    schedule: SchedulingRun,
    effective_date: date,
) -> dict[str, object]:
    if (
        effective_date < run.as_of_date or effective_date > run.horizon_date
        or mrp.as_of_date != effective_date or schedule.as_of_date != effective_date
        or mrp.horizon_date != run.horizon_date or schedule.horizon_date != run.horizon_date
    ):
        raise ValueError("revision effective date must match source MRP and schedule dates")
    if (
        mrp.company_id != run.company_id
        or mrp.order_run_id != run.sales_order_run_id
        or mrp.credit_run_id != run.credit_run_id
        or mrp.inventory_run_id != run.inventory_run_id
        or mrp.manufacturing_revision_id != run.manufacturing_revision_id
        or schedule.mrp_run_id != mrp.id
        or schedule.company_id != run.company_id
        or schedule.company_simulation_run_id != run.company_simulation_run_id
        or schedule.credit_run_id != run.credit_run_id
        or schedule.inventory_run_id != run.inventory_run_id
        or schedule.procurement_run_id != mrp.procurement_run_id
        or schedule.manufacturing_revision_id != run.manufacturing_revision_id
    ):
        raise ValueError("revision MRP and schedule source lineage is incompatible")
    snapshot_row = session.scalar(select(MRPCommitmentSnapshot).where(
        MRPCommitmentSnapshot.mrp_run_id == mrp.id,
    ))
    if snapshot_row is None or snapshot_row.execution_run_id != run.id:
        raise ValueError("revision MRP run has no commitment snapshot for this execution run")
    try:
        saved_snapshot = json.loads(snapshot_row.snapshot_json)
    except json.JSONDecodeError as exc:
        raise ValueError("revision MRP commitment snapshot is invalid JSON") from exc
    current_snapshot = production_commitments(session, run.name, effective_date)
    if saved_snapshot != current_snapshot:
        raise ValueError("revision MRP commitment snapshot is stale")
    if (
        schedule.execution_run_id != run.id
        or schedule.capacity_snapshot_as_of != effective_date
        or schedule.capacity_snapshot_json is None
        or schedule.capacity_snapshot_hash is None
    ):
        raise ValueError("revision schedule has no dated execution capacity snapshot")
    try:
        saved_capacity_snapshot = json.loads(schedule.capacity_snapshot_json)
    except json.JSONDecodeError as exc:
        raise ValueError("revision schedule capacity snapshot is invalid JSON") from exc
    current_capacity_snapshot = capacity_commitment_snapshot(
        session, run.name, effective_date,
    )
    _reject_unresolved_elapsed_capacity(current_capacity_snapshot)
    if (
        saved_capacity_snapshot != current_capacity_snapshot
        or schedule.capacity_snapshot_hash != current_capacity_snapshot["fingerprint"]
    ):
        raise ValueError("revision schedule capacity snapshot is stale")
    _validate_revision_commercial_snapshot(
        session, run, mrp, effective_date,
    )
    validation = validate_schedule(session, schedule.id)
    if not validation["valid"]:
        raise ValueError("revision source schedule has persisted validation violations")
    return {
        "mrp": mrp,
        "schedule": schedule,
        "commitment_snapshot": current_snapshot,
        "capacity_snapshot_hash": current_capacity_snapshot["fingerprint"],
    }


def _order_status_at(session: Session, order: ProductionOrder, as_of: date) -> str:
    event = session.scalar(select(ProductionOrderEvent).where(
        ProductionOrderEvent.production_order_id == order.id,
        ProductionOrderEvent.event_date <= as_of,
    ).order_by(ProductionOrderEvent.event_date.desc(), ProductionOrderEvent.sequence.desc()).limit(1))
    return "awaiting_release" if event is None else event.status


def _append_order_event(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    event_date: date,
    status: str,
    reason_code: str,
    source: str,
    detail: dict[str, object] | None = None,
) -> ProductionOrderEvent:
    previous = session.scalar(select(ProductionOrderEvent).where(
        ProductionOrderEvent.production_order_id == order.id
    ).order_by(ProductionOrderEvent.sequence.desc()).limit(1))
    if previous is not None:
        if event_date < previous.event_date:
            raise ValueError("production order events must be entered chronologically")
        if event_date == previous.event_date and previous.status == status and previous.reason_code == reason_code:
            return previous
    event_row = ProductionOrderEvent(
        execution_run_id=run.id,
        production_order_id=order.id,
        event_date=event_date,
        sequence=1 if previous is None else previous.sequence + 1,
        status=status,
        reason_code=reason_code,
        source=source,
        detail_json=_json(detail or {}),
        idempotency_key=f"execution-order:{order.id}:{event_date.isoformat()}:{1 if previous is None else previous.sequence + 1}",
    )
    session.add(event_row)
    order.status = status
    session.flush()
    return event_row


def _physical_snapshot_hashes(session: Session, run_key: str, as_of: date) -> tuple[str, str, int]:
    snapshot = inventory_snapshot(session, run_key, as_of)
    physical = [
        (
            row["item_code"], row["facility_id"], row["warehouse_code"],
            row["location_code"], str(row["quantity"]),
        )
        for row in snapshot["locations"]
    ]
    carrying = [
        (
            row["item_code"], row["facility_id"], row["warehouse_code"],
            row["location_code"], str(row["carrying_value_gbp"]),
        )
        for row in snapshot["locations"]
    ]
    movement_max = session.scalar(select(func.max(InventoryMovement.id)).where(
        InventoryMovement.run_id == session.scalar(
            select(InventoryRun.id).where(InventoryRun.run_key == run_key)
        ),
        InventoryMovement.effective_date <= as_of,
    )) or 0
    return _sha(physical), _sha(carrying), int(movement_max)


def _inventory_snapshot_fingerprint(snapshot: dict[str, object]) -> str:
    return _sha({
        "pools": [
            (
                row["item_code"], row["facility_id"], str(row["quantity"]),
                str(row["carrying_value_gbp"]),
            )
            for row in snapshot["pools"]
        ],
        "locations": [
            (
                row["item_code"], row["facility_id"], row["warehouse_code"],
                row["location_code"], str(row["quantity"]),
                str(row["carrying_value_gbp"]), str(row["reserved_quantity"]),
            )
            for row in snapshot["locations"]
        ],
    })


def _source_inventory_items(
    session: Session, company_id: int,
) -> dict[int, list[InventoryItem]]:
    items = session.scalars(select(InventoryItem).where(
        InventoryItem.company_id == company_id,
        InventoryItem.source_type == "material",
    ).order_by(InventoryItem.item_code, InventoryItem.id)).all()
    result: dict[int, list[InventoryItem]] = defaultdict(list)
    for item in items:
        if item.material_id is not None:
            result[item.material_id].append(item)
    return result


def _effective_bom(
    session: Session, product_id: int, effective_date: date,
) -> tuple[BomVersion, list[tuple[BomLine, Material]]]:
    versions = session.scalars(select(BomVersion).where(
        BomVersion.product_id == product_id,
        BomVersion.effective_from <= effective_date,
        (BomVersion.effective_to.is_(None) | (BomVersion.effective_to >= effective_date)),
    ).order_by(BomVersion.effective_from.desc(), BomVersion.id.desc())).all()
    if len(versions) != 1:
        raise ValueError(f"expected exactly one effective BOM for product {product_id} on {effective_date}")
    rows = session.execute(select(BomLine, Material).join(
        Material, Material.id == BomLine.material_id
    ).where(BomLine.bom_id == versions[0].id).order_by(BomLine.id)).all()
    if not rows:
        raise ValueError(f"effective BOM contains no components for product {product_id}")
    return versions[0], list(rows)


def _production_operation_sequence(
    session: Session,
    product_id: int,
    routing_sequence: int,
) -> int:
    sequences = session.scalars(select(RoutingOperation.sequence).where(
        RoutingOperation.product_id == product_id,
    ).order_by(RoutingOperation.sequence)).all()
    try:
        return sequences.index(routing_sequence) + 1
    except ValueError as error:
        raise ValueError(
            f"BOM material references missing routing operation {routing_sequence}"
        ) from error


def _quantity_rounding(
    quantity: Decimal, item: InventoryItem | None, unit: str, config: ExecutionConfig,
) -> tuple[Decimal, str]:
    if item is not None:
        if item.unit != unit:
            raise ValueError(f"BOM and inventory units differ for {item.item_code}")
        if unit == config.countable_unit and not item.countable:
            raise ValueError(f"countable unit {unit} is configured as fractional for {item.item_code}")
        scale = 0 if item.countable else item.quantity_scale
    else:
        scale = 0 if unit == config.countable_unit else config.default_fractional_quantity_scale
    increment = D(1).scaleb(-scale)
    rounded = quantity.quantize(increment, rounding=ROUND_CEILING)
    method = "round_up_to_whole_each" if scale == 0 else f"round_up_to_{scale}_decimal_places"
    return rounded, method


def _frozen_bom_lines(
    session: Session,
    company_id: int,
    batch: ScheduleBatch,
    config: ExecutionConfig,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    if batch.scheduled_start_at is None:
        raise ValueError("scheduled production batch has no planned start timestamp")
    bom, rows = _effective_bom(session, batch.product_id, batch.scheduled_start_at.date())
    item_by_material = _source_inventory_items(session, company_id)
    frozen: list[dict[str, object]] = []
    requirements: list[dict[str, object]] = []
    routing_sequences = list(session.scalars(select(RoutingOperation.sequence).where(
        RoutingOperation.product_id == batch.product_id,
    ).order_by(RoutingOperation.sequence)))
    for sequence, (line, material) in enumerate(rows, start=1):
        if (
            line.operation_sequence is not None
            and line.operation_sequence not in routing_sequences
        ):
            raise ValueError(
                f"BOM material {material.code} references missing routing operation "
                f"{line.operation_sequence}"
            )
        category = material.category.strip().lower()
        is_service = any(label in category for label in config.non_inventory_categories)
        candidates = item_by_material.get(material.id, [])
        item = None
        if not is_service:
            if len(candidates) != 1:
                raise ValueError(
                    f"expected one inventory item for BOM material {material.code}; found {len(candidates)}"
                )
            item = candidates[0]
            if item.category not in {"raw_materials", "purchased_components"}:
                raise ValueError(f"BOM material {material.code} maps to a non-consumable inventory category")
            requirement_type = (
                "raw_material" if item.category == "raw_materials" else "purchased_component"
            )
        else:
            requirement_type = "non_inventory_service"
        unit = line.unit
        if unit != material.unit:
            raise ValueError(f"BOM unit does not match material master for {material.code}")
        base_quantity = batch.planned_start_quantity * D(line.quantity)
        unrounded = base_quantity / (D(1) - D(line.scrap_rate))
        required_quantity, rounding_method = _quantity_rounding(
            unrounded, item, unit, config,
        )
        if required_quantity <= 0:
            raise ValueError(f"derived material requirement is not positive for {material.code}")
        frozen.append({
            "sequence": sequence,
            "bom_line_id": line.id,
            "material_id": material.id,
            "material_code": material.code,
            "inventory_item_id": None if item is None else item.id,
            "inventory_item_code": None if item is None else item.item_code,
            "inventory_category": None if item is None else item.category,
            "requirement_type": requirement_type,
            "unit": unit,
            "quantity_per_start_unit": str(line.quantity),
            "scrap_rate": str(line.scrap_rate),
            "base_quantity": str(base_quantity),
            "required_quantity": str(required_quantity),
            "rounding_method": rounding_method,
            "allocation_method": "batch_staging",
            "operation_sequence": line.operation_sequence,
        })
        requirements.append({
            "sequence": sequence,
            "bom_line_id": line.id,
            "material_id": material.id,
            "inventory_item_id": None if item is None else item.id,
            "facility_id": batch.facility_id,
            "requirement_type": requirement_type,
            "material_code": material.code,
            "unit": unit,
            "base_quantity": base_quantity,
            "scrap_rate": D(line.scrap_rate),
            "required_quantity": required_quantity,
            "rounding_method": rounding_method,
            "operation_sequence": line.operation_sequence,
        })
    return {
        "bom_id": bom.id,
        "bom_version": bom.version,
        "effective_from": bom.effective_from.isoformat(),
        "effective_to": None if bom.effective_to is None else bom.effective_to.isoformat(),
        "requirements": frozen,
        "quantity_basis": "scheduled planned_start_quantity; routing yield is not applied a second time",
        "scrap_convention": "gross input = base requirement / (1 - scrap rate)",
    }, requirements


def create_execution_run(
    session: Session,
    name: str,
    schedule_name: str,
    *,
    inventory_run_key: str | None = None,
    as_of: date | None = None,
    horizon: date | None = None,
    config: ExecutionConfig | None = None,
    release_policy: str | None = None,
    release_window_days: int | None = None,
) -> dict[str, object]:
    config = config or load_execution_config()
    if not name.strip() or len(name) > 100:
        raise ValueError("execution run name must contain 1 to 100 characters")
    if release_policy is not None:
        config = config.model_copy(update={"release_policy": release_policy})
    if release_window_days is not None:
        config = config.model_copy(update={"release_window_days": release_window_days})
    config = ExecutionConfig.model_validate(config.model_dump())
    config_json = canonical_execution_config(config)
    config_hash = digest(config_json)
    with session.begin():
        schedule = session.scalar(select(SchedulingRun).where(SchedulingRun.name == schedule_name))
        if schedule is None:
            raise ValueError(f"source schedule not found: {schedule_name}")
        mrp = session.get(MRPRun, schedule.mrp_run_id)
        company = session.get(Company, schedule.company_id)
        if mrp is None or company is None:
            raise ValueError("source schedule company or MRP run is missing")
        selected_as_of = schedule.as_of_date if as_of is None else as_of
        selected_horizon = schedule.horizon_date if horizon is None else horizon
        if selected_as_of != schedule.as_of_date or selected_horizon != schedule.horizon_date:
            raise ValueError("execution dates must match the source schedule snapshot")
        if (
            schedule.company_id != mrp.company_id
            or schedule.company_simulation_run_id != mrp_order_company_run_id(session, mrp)
            or schedule.credit_run_id != mrp.credit_run_id
            or schedule.inventory_run_id != mrp.inventory_run_id
            or schedule.procurement_run_id != mrp.procurement_run_id
            or schedule.manufacturing_revision_id != mrp.manufacturing_revision_id
        ):
            raise ValueError("source schedule and MRP lineage are incompatible")
        revision = session.get(ManufacturingRevision, schedule.manufacturing_revision_id)
        if (
            revision is None or revision.company_id != company.id
            or digest(revision.payload) != revision.digest
            or master_fingerprint(session, company.id) != revision.master_digest
        ):
            raise ValueError("manufacturing configuration is invalid or master data has changed")
        Snapshot.model_validate_json(revision.payload)
        source_inventory = session.get(InventoryRun, schedule.inventory_run_id)
        if source_inventory is None or source_inventory.id != mrp.inventory_run_id:
            raise ValueError("schedule and MRP source inventory lineage is incompatible")
        inventory_key = inventory_run_key or source_inventory.run_key
        inventory_run = session.scalar(select(InventoryRun).where(
            InventoryRun.run_key == inventory_key
        )) if inventory_key else None
        if (
            inventory_run is None or inventory_run.company_id != company.id
            or inventory_run.run_type == "opening"
            or selected_as_of < inventory_run.start_date
            or (inventory_run.end_date is not None and selected_horizon > inventory_run.end_date)
        ):
            raise ValueError("execution inventory must be a compatible non-opening run covering the schedule")
        if schedule.procurement_run_id is not None:
            from enterprisesim.procurement.models import ProcurementRun

            procurement = session.get(ProcurementRun, schedule.procurement_run_id)
            if procurement is None or procurement.inventory_run_id != source_inventory.id:
                raise ValueError("source procurement run is incompatible with schedule inventory")
        credit_run = session.get(CreditRun, schedule.credit_run_id)
        order_run = session.get(OrderRun, mrp.order_run_id)
        company_run = session.get(CompanySimulationRun, schedule.company_simulation_run_id)
        if (
            credit_run is None or credit_run.order_run_id != mrp.order_run_id
            or order_run is None or company_run is None
            or company_run.company_id != company.id
            or order_run.company_run_id != company_run.id
        ):
            raise ValueError("source commercial and credit run lineage is incompatible")
        snapshot_before = inventory_snapshot(session, inventory_run.run_key, selected_as_of)
        source_snapshot = inventory_snapshot(session, source_inventory.run_key, selected_as_of)
        baseline_hash = _inventory_snapshot_fingerprint(snapshot_before)
        if baseline_hash != _inventory_snapshot_fingerprint(source_snapshot):
            raise ValueError(
                "execution inventory snapshot must match the source schedule inventory at the execution date"
            )
        input_hash = _sha((
            schedule.input_hash, mrp.input_hash, inventory_run.id, baseline_hash,
            revision.digest, selected_as_of, selected_horizon, config_hash,
        ))
        existing = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == name
        ))
        if existing is not None:
            if existing.input_hash != input_hash:
                raise ValueError("execution run name already exists with different inputs")
            _execution_revisions(session, existing)
            _latest_plan_revision(session, existing)
            return {"run": existing.name, "input_hash": existing.input_hash, "idempotent_replay": True}
        run = ManufacturingExecutionRun(
            name=name,
            company_id=company.id,
            company_simulation_run_id=company_run.id,
            scheduling_run_id=schedule.id,
            mrp_run_id=mrp.id,
            inventory_run_id=inventory_run.id,
            procurement_run_id=schedule.procurement_run_id,
            sales_order_run_id=order_run.id,
            credit_run_id=credit_run.id,
            manufacturing_revision_id=revision.id,
            as_of_date=selected_as_of,
            horizon_date=selected_horizon,
            release_policy=config.release_policy,
            release_window_days=config.release_window_days,
            config_version=config.version,
            config_json=config_json,
            config_hash=config_hash,
            input_hash=input_hash,
            inventory_baseline_hash=baseline_hash,
        )
        session.add(run)
        session.flush()
        plan_revision = ExecutionPlanRevision(
            execution_run_id=run.id,
            revision_number=1,
            mrp_run_id=run.mrp_run_id,
            scheduling_run_id=run.scheduling_run_id,
            effective_date=run.as_of_date,
            input_hash=run.input_hash,
            creation_source="execution_run_creation",
        )
        session.add(plan_revision)
        session.flush()
        _append_revision_event(
            session, run, plan_revision, selected_as_of, "active", "initial_plan_activated",
        )
        return {
            "run": run.name,
            "scheduling_run": schedule.name,
            "mrp_run": mrp.name,
            "inventory_run": inventory_run.run_key,
            "procurement_run_id": run.procurement_run_id,
            "credit_policy": credit_run.policy_name,
            "as_of": selected_as_of.isoformat(),
            "horizon": selected_horizon.isoformat(),
            "release_policy": run.release_policy,
            "release_window_days": run.release_window_days,
            "input_hash": input_hash,
            "idempotent_replay": False,
        }


def create_execution_plan_revision(
    session: Session,
    execution_run_name: str,
    mrp_run_name: str,
    schedule_run_name: str,
    effective_date: date,
) -> dict[str, object]:
    """Atomically activate a new dated plan, superseding unreleased prior work."""
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == execution_run_name,
        ).with_for_update())
        if run is None:
            raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        revisions = _execution_revisions(session, run)
        previous = _latest_plan_revision(session, run)
        if effective_date <= previous.effective_date:
            raise ValueError("new plan revision must have a later effective date")
        _lock_sales_order_lineage(session, run.sales_order_run_id)
        latest_order_event_date = session.scalar(select(func.max(
            ProductionOrderEvent.event_date
        )).where(ProductionOrderEvent.execution_run_id == run.id))
        if latest_order_event_date is not None and latest_order_event_date > effective_date:
            raise ValueError("revision effective date cannot precede recorded production order events")
        mrp = session.scalar(select(MRPRun).where(MRPRun.name == mrp_run_name))
        schedule = session.scalar(select(SchedulingRun).where(SchedulingRun.name == schedule_run_name))
        if mrp is None or schedule is None:
            raise ValueError("revision source MRP run or schedule was not found")
        source = _revision_source_facts(session, run, mrp, schedule, effective_date)
        revision_number = len(revisions) + 1
        input_hash = _revision_input_hash(
            run.id, revision_number, previous.id, mrp, schedule, effective_date,
            source["commitment_snapshot"], source["capacity_snapshot_hash"],
        )
        revision = ExecutionPlanRevision(
            execution_run_id=run.id,
            revision_number=revision_number,
            mrp_run_id=mrp.id,
            scheduling_run_id=schedule.id,
            effective_date=effective_date,
            predecessor_revision_id=previous.id,
            input_hash=input_hash,
            creation_source="dated_replanning",
        )
        session.add(revision)
        session.flush()

        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
        ).order_by(ProductionOrder.id)).all()
        superseded_count = 0
        for order in orders:
            if order.plan_revision_id == previous.id:
                status = _order_status_at(session, order, effective_date)
                if status not in {"released", "cancelled"}:
                    superseded_count += 1
                    _append_order_event(
                        session, run, order, effective_date, "resource_blocked",
                        "plan_revision_superseded", "plan_revision_activation",
                        {"superseded_by_revision": revision_number},
                    )

        _append_revision_event(
            session, run, previous, effective_date, "superseded",
            "superseded_by_revision",
        )
        _append_revision_event(
            session, run, revision, effective_date, "active", "plan_revision_activated",
        )
        return {
            "run": run.name,
            "revision_number": revision.revision_number,
            "revision_id": revision.id,
            "predecessor_revision_number": previous.revision_number,
            "mrp_run": mrp.name,
            "schedule_run": schedule.name,
            "effective_date": effective_date.isoformat(),
            "input_hash": input_hash,
            "superseded_unreleased_orders": superseded_count,
            "additional_releases_authorized": False,
            "capacity_continuity": "hourly_machine_and_labour_loads_enforced",
            "machine_identity_granularity": "work_centre_only",
        }


def mrp_order_company_run_id(session: Session, mrp: MRPRun) -> int | None:
    order_run = session.get(OrderRun, mrp.order_run_id)
    return None if order_run is None else order_run.company_run_id


def _routing_snapshot(
    session: Session, batch: ScheduleBatch,
) -> tuple[list[dict[str, object]], list[ScheduleOperation]]:
    operations = session.scalars(select(ScheduleOperation).where(
        ScheduleOperation.schedule_batch_id == batch.id
    ).order_by(ScheduleOperation.sequence)).all()
    work_centres = {
        row.id: row.code for row in session.scalars(select(WorkCentre))
    }
    frozen = []
    for operation in operations:
        frozen.append({
            "sequence": operation.sequence,
            "operation_code": operation.operation_code,
            "work_centre_id": operation.work_centre_id,
            "work_centre_code": work_centres.get(operation.work_centre_id),
            "outsourced": operation.outsourced,
            "setup_hours": str(operation.setup_hours),
            "machine_hours": str(operation.machine_hours),
            "labour_hours": str(operation.labour_hours),
            "input_quantity": str(operation.input_quantity),
            "output_quantity": str(operation.output_quantity),
            "yield_fraction": str(operation.yield_fraction),
            "planned_start_at": None if operation.start_at is None else operation.start_at.isoformat(),
            "planned_completion_at": None if operation.end_at is None else operation.end_at.isoformat(),
            "external_lead_days": operation.external_lead_days,
        })
    return frozen, operations


def generate_production_orders(session: Session, execution_run_name: str) -> dict[str, object]:
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == execution_run_name,
        ).with_for_update())
        if run is None:
            raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        plan_revision = _latest_plan_revision(session, run)
        schedule = session.get(SchedulingRun, plan_revision.scheduling_run_id)
        if schedule is None:
            raise ValueError("source schedule is missing")
        validation = validate_schedule(session, schedule.id)
        if not validation["valid"]:
            raise ValueError("source schedule has persisted validation violations")
        config = ExecutionConfig.model_validate_json(run.config_json)
        company = session.get(Company, run.company_id)
        if company is None:
            raise ValueError("execution company is missing")
        profile_by_product = {
            row.product_id: row for row in session.scalars(select(ProductProfile))
        }
        batches = session.scalars(select(ScheduleBatch).where(
            ScheduleBatch.schedule_run_id == schedule.id,
            ScheduleBatch.schedule_status == "scheduled",
        ).order_by(ScheduleBatch.scheduled_start_at, ScheduleBatch.requested_delivery_date,
                   ScheduleBatch.id)).all()
        existing = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.plan_revision_id == plan_revision.id,
        )).all()
        if existing:
            if len(existing) != len(batches):
                raise ValueError("execution plan revision contains an incomplete production order population")
            if any(order.plan_revision_id != plan_revision.id for order in existing):
                raise ValueError("production order plan revision does not match execution lineage")
            return {
                "run": run.name,
                "revision_number": plan_revision.revision_number,
                "source_scheduled_batch_count": len(batches),
                "production_orders_created": len(existing),
                "idempotent_replay": True,
            }
        created = 0
        for batch in batches:
            profile = profile_by_product.get(batch.product_id)
            if profile is None or profile.product_type != "manufactured":
                raise ValueError(f"scheduled batch {batch.id} is not a manufactured product")
            routing_json, source_operations = _routing_snapshot(session, batch)
            bom_snapshot, requirements = _frozen_bom_lines(
                session, company.id, batch, config,
            )
            input_hash = _sha({
                "batch_id": batch.id,
                "schedule_input_hash": schedule.input_hash,
                "bom": bom_snapshot,
                "routing": routing_json,
                "planned_start_quantity": str(batch.planned_start_quantity),
                "planned_good_output": str(batch.planned_good_output),
            })
            reference = f"PO-{run.id:05d}-{batch.id:08d}"
            order = ProductionOrder(
                execution_run_id=run.id,
                plan_revision_id=plan_revision.id,
                schedule_batch_id=batch.id,
                reference=reference,
                product_id=batch.product_id,
                facility_id=batch.facility_id,
                manufacturing_revision_id=run.manufacturing_revision_id,
                planned_start_quantity=batch.planned_start_quantity,
                expected_good_output=batch.planned_good_output,
                required_good_output=batch.required_good_output,
                planned_start_at=batch.scheduled_start_at,
                planned_completion_at=batch.scheduled_completion_at,
                requested_delivery_date=batch.requested_delivery_date,
                commercial_priority=batch.commercial_priority,
                source_order_references_json=batch.source_order_references_json,
                frozen_bom_json=_json(bom_snapshot),
                frozen_routing_json=_json(routing_json),
                frozen_input_hash=input_hash,
                created_date=plan_revision.effective_date,
                status=(
                    "awaiting_release" if plan_revision.revision_number == 1
                    else "resource_blocked"
                ),
            )
            session.add(order)
            session.flush()
            for schedule_link in session.scalars(select(ScheduleBatchOrderLine).where(
                ScheduleBatchOrderLine.schedule_batch_id == batch.id
            ).order_by(ScheduleBatchOrderLine.order_line_id)):
                session.add(ProductionOrderPegging(
                    production_order_id=order.id,
                    order_id=schedule_link.order_id,
                    order_line_id=schedule_link.order_line_id,
                    allocated_good_quantity=schedule_link.allocated_good_quantity,
                    requested_delivery_date=schedule_link.requested_delivery_date,
                    commercial_priority=schedule_link.commercial_priority,
                ))
            for sequence, source_op in enumerate(source_operations, start=1):
                op = ProductionOrderOperation(
                    production_order_id=order.id,
                    sequence=sequence,
                    operation_code=source_op.operation_code,
                    work_centre_id=source_op.work_centre_id,
                    outsourced=source_op.outsourced,
                    setup_hours=source_op.setup_hours,
                    machine_hours=source_op.machine_hours,
                    labour_hours=source_op.labour_hours,
                    input_quantity=source_op.input_quantity,
                    output_quantity=source_op.output_quantity,
                    yield_fraction=source_op.yield_fraction,
                    planned_start_at=source_op.start_at,
                    planned_completion_at=source_op.end_at,
                    external_lead_days=source_op.external_lead_days,
                )
                session.add(op)
                session.flush()
                if source_op.outsourced:
                    session.add(ProductionMaterialRequirement(
                        production_order_id=order.id,
                        sequence=100000 + sequence,
                        operation_id=op.id,
                        facility_id=batch.facility_id,
                        requirement_type="outsourced_processing",
                        material_code=source_op.operation_code,
                        unit="operation_units",
                        base_quantity=source_op.input_quantity,
                        scrap_rate=ZERO,
                        required_quantity=source_op.input_quantity,
                        rounding_method="routing_input_quantity",
                        allocation_method="external_service_not_stocked",
                    ))
            for requirement in requirements:
                routing_sequence = requirement.pop("operation_sequence")
                operation_sequence = (
                    None if routing_sequence is None else _production_operation_sequence(
                        session, batch.product_id, routing_sequence,
                    )
                )
                requirement["operation_id"] = (
                    None if operation_sequence is None else session.scalar(select(
                        ProductionOrderOperation.id,
                    ).where(
                        ProductionOrderOperation.production_order_id == order.id,
                        ProductionOrderOperation.sequence == operation_sequence,
                    ))
                )
                if operation_sequence is not None and requirement["operation_id"] is None:
                    raise ValueError(
                        f"BOM requirement references missing frozen operation "
                        f"{operation_sequence}"
                    )
                session.add(ProductionMaterialRequirement(
                    production_order_id=order.id,
                    **requirement,
                ))
            session.add(ProductionOrderEvent(
                execution_run_id=run.id,
                production_order_id=order.id,
                event_date=plan_revision.effective_date,
                sequence=1,
                status=(
                    "awaiting_release" if plan_revision.revision_number == 1
                    else "resource_blocked"
                ),
                reason_code=(
                    "production_order_created" if plan_revision.revision_number == 1
                    else "later_revision_release_safety_gate"
                ),
                source="schedule_snapshot",
                detail_json=_json({
                    "schedule_batch_id": batch.id,
                    "plan_revision_number": plan_revision.revision_number,
                }),
                idempotency_key=(
                    f"execution-order:{order.id}:{plan_revision.effective_date.isoformat()}:1"
                ),
            ))
            created += 1
        session.flush()
        return {
            "run": run.name,
            "revision_number": plan_revision.revision_number,
            "source_scheduled_batch_count": len(batches),
            "production_orders_created": created,
            "idempotent_replay": False,
            "additional_releases_authorized": plan_revision.revision_number == 1,
        }


def _commercial_blockers(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    as_of: date,
) -> list[str]:
    blockers: list[str] = []
    pegging = session.scalars(select(ProductionOrderPegging).where(
        ProductionOrderPegging.production_order_id == order.id
    ).order_by(ProductionOrderPegging.order_line_id)).all()
    if not pegging:
        return ["missing_commercial_pegging"]
    for link in pegging:
        sales_order = session.get(SalesOrder, link.order_id)
        line = session.get(SalesOrderLine, link.order_line_id)
        if sales_order is None or line is None or line.order_id != sales_order.id:
            blockers.append("invalid_commercial_pegging")
            continue
        if sales_order.run_id != run.sales_order_run_id or sales_order.company_run_id != run.company_simulation_run_id:
            blockers.append("commercial_run_mismatch")
        if sales_order.created_date > as_of:
            blockers.append("commercial_commitment_not_yet_created")
        cancelled = session.scalar(select(func.coalesce(func.sum(SalesOrderCancellation.quantity), 0)).where(
            SalesOrderCancellation.order_line_id == line.id,
            SalesOrderCancellation.event_date <= as_of,
        )) or 0
        outstanding_quantity = max(0, line.ordered_quantity - int(cancelled))
        if outstanding_quantity < link.allocated_good_quantity:
            blockers.append("commercial_quantity_cancelled")
        order_events = session.scalars(select(SalesOrderEvent).where(
            SalesOrderEvent.order_id == sales_order.id,
            SalesOrderEvent.event_type == "credit_status",
            SalesOrderEvent.event_date <= as_of,
        ).order_by(SalesOrderEvent.event_date.desc(), SalesOrderEvent.id.desc()).limit(1)).all()
        event_status = order_events[0].value if order_events else sales_order.initial_credit_status
        decisions = session.scalars(select(CreditDecision).where(
            CreditDecision.run_id == run.credit_run_id,
            CreditDecision.order_id == sales_order.id,
            CreditDecision.decision_date <= as_of,
        ).order_by(CreditDecision.decision_date.desc(), CreditDecision.sequence.desc()).limit(1)).all()
        overrides = session.scalars(select(CreditManualOverride).where(
            CreditManualOverride.run_id == run.credit_run_id,
            CreditManualOverride.order_id == sales_order.id,
            CreditManualOverride.decision_date <= as_of,
        ).order_by(CreditManualOverride.decision_date.desc(), CreditManualOverride.id.desc()).limit(1)).all()
        credit_status = "approved" if event_status == "released" else "pending"
        if decisions:
            credit_status = decisions[0].status
        if overrides:
            credit_status = overrides[0].status
        if credit_status != "approved":
            blockers.append("credit_not_approved")
        projection = session.scalars(select(CustomerStateProjection).where(
            CustomerStateProjection.company_run_id == run.company_simulation_run_id,
            CustomerStateProjection.customer_id == sales_order.customer_id,
            CustomerStateProjection.effective_date <= as_of,
        ).order_by(CustomerStateProjection.effective_date.desc(), CustomerStateProjection.sequence.desc()).limit(1)).all()
        if projection and projection[0].credit_restricted:
            blockers.append("customer_credit_restricted")
    return sorted(set(blockers))


def _released_commitments(session: Session, run: ManufacturingExecutionRun, as_of: date) -> dict[int, Decimal]:
    totals: dict[int, Decimal] = defaultdict(Decimal)
    links = session.execute(select(ProductionOrder, ProductionOrderPegging).join(
        ProductionOrderPegging, ProductionOrderPegging.production_order_id == ProductionOrder.id
    ).where(ProductionOrder.execution_run_id == run.id, ProductionOrder.created_date <= as_of)).all()
    status_by_order: dict[int, str] = {}
    for order, link in links:
        if order.id not in status_by_order:
            status_by_order[order.id] = _order_status_at(session, order, as_of)
        if status_by_order[order.id] == "released":
            totals[link.order_line_id] += link.allocated_good_quantity
    return totals


def _commitment_excess(
    session: Session, commitments: dict[int, Decimal], as_of: date,
) -> list[dict[str, object]]:
    excess = []
    for line_id, quantity in sorted(commitments.items()):
        line = session.get(SalesOrderLine, line_id)
        if line is None:
            raise ValueError(f"committed sales order line missing: {line_id}")
        cancelled = session.scalar(select(func.coalesce(func.sum(SalesOrderCancellation.quantity), 0)).where(
            SalesOrderCancellation.order_line_id == line_id,
            SalesOrderCancellation.event_date <= as_of,
        ))
        outstanding = D(line.ordered_quantity) - D(cancelled)
        if quantity > outstanding:
            excess.append({
                "order_line_id": line_id,
                "outstanding_quantity": str(outstanding),
                "released_quantity": str(quantity),
                "excess_quantity": str(quantity - outstanding),
                "reason": "customer_cancellation_requires_review",
            })
    return excess


def _order_sort_key(
    run: ManufacturingExecutionRun, order: ProductionOrder,
) -> tuple[object, ...]:
    if run.release_policy == "earliest_customer_due_date":
        return (order.requested_delivery_date, order.planned_start_at, order.reference)
    if run.release_policy == "commercial_priority":
        return (POLICY_ORDER.get(order.commercial_priority, 99),
                order.planned_start_at, order.requested_delivery_date, order.reference)
    return (order.planned_start_at, order.requested_delivery_date,
            POLICY_ORDER.get(order.commercial_priority, 99), order.reference)


def _available_location_candidates(
    session: Session,
    run: ManufacturingExecutionRun,
    item: InventoryItem,
    facility_id: int,
    as_of: date,
    location_types: list[str],
) -> list[dict[str, object]]:
    inventory_run = session.get(InventoryRun, run.inventory_run_id)
    if inventory_run is None:
        raise ValueError("execution inventory run is missing")
    snapshot = inventory_snapshot(session, inventory_run.run_key, as_of)
    type_rank = {value: index for index, value in enumerate(location_types)}
    return sorted(
        [
            row for row in snapshot["locations"]
            if row["item_code"] == item.item_code
            and row["facility_id"] == facility_id
            and row["location_type"] in type_rank
            and row["stock_condition"] == "serviceable"
            and D(row["available_quantity"]) > 0
        ],
        key=lambda row: (type_rank[row["location_type"]], row["warehouse_code"], row["location_code"]),
    )


def _allocate_requirements(
    session: Session,
    run: ManufacturingExecutionRun,
    order: ProductionOrder,
    as_of: date,
    config: ExecutionConfig,
) -> tuple[list[tuple[ProductionMaterialRequirement, InventoryItem, dict[str, object], Decimal]], list[dict[str, object]]]:
    requirements = session.scalars(select(ProductionMaterialRequirement).where(
        ProductionMaterialRequirement.production_order_id == order.id,
        ProductionMaterialRequirement.requirement_type.in_(PHYSICAL_REQUIREMENT_TYPES),
    ).order_by(ProductionMaterialRequirement.inventory_item_id,
               ProductionMaterialRequirement.sequence)).all()
    if not requirements:
        return [], [{"reason_code": "no_physical_material_requirements"}]
    allocation: list[tuple[ProductionMaterialRequirement, InventoryItem, dict[str, object], Decimal]] = []
    shortages: list[dict[str, object]] = []
    already_planned: dict[tuple[int, int, str], Decimal] = defaultdict(Decimal)
    for requirement in requirements:
        item = session.get(InventoryItem, requirement.inventory_item_id)
        if (
            item is None or item.company_id != run.company_id
            or item.category not in {"raw_materials", "purchased_components"}
            or item.unit != requirement.unit
        ):
            shortages.append({
                "material_code": requirement.material_code,
                "reason_code": "invalid_material_inventory_mapping",
            })
            continue
        remaining = requirement.required_quantity
        candidates = _available_location_candidates(
            session, run, item, requirement.facility_id, as_of,
            config.physical_location_types,
        )
        for candidate in candidates:
            key = (item.id, requirement.facility_id, str(candidate["location_code"]))
            available = D(candidate["available_quantity"]) - already_planned[key]
            take = min(remaining, available)
            if take > 0:
                allocation.append((requirement, item, candidate, take))
                already_planned[key] += take
                remaining -= take
            if remaining == 0:
                break
        if remaining > 0:
            total_available = sum(
                (D(row["available_quantity"]) for row in candidates), ZERO
            )
            shortages.append({
                "material_code": requirement.material_code,
                "required_quantity": str(requirement.required_quantity),
                "available_quantity": str(total_available),
                "unit": requirement.unit,
                "reason_code": "insufficient_physical_inventory",
            })
    return allocation, shortages


def release_production_orders(
    session: Session,
    execution_run_name: str,
    as_of: date,
    *,
    order_references: list[str] | None = None,
) -> dict[str, object]:
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == execution_run_name
        ).with_for_update())
        if run is None:
            raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        latest_revision = _latest_plan_revision(session, run)
        if as_of < latest_revision.effective_date:
            raise ValueError("release date precedes the latest activated plan revision")
        active_revision = _active_plan_revision_at(session, run, as_of)
        if as_of < run.as_of_date or as_of > run.horizon_date:
            raise ValueError("release date is outside the execution run")
        inventory_run = session.get(InventoryRun, run.inventory_run_id)
        if (
            inventory_run is None or as_of < inventory_run.start_date
            or (inventory_run.end_date is not None and as_of > inventory_run.end_date)
        ):
            raise ValueError("release date is outside the execution inventory run")
        config = ExecutionConfig.model_validate_json(run.config_json)
        backend_capability = revised_release_capability(
            session.get_bind().dialect.name,
        )
        query = select(ProductionOrder).where(ProductionOrder.execution_run_id == run.id)
        if order_references:
            query = query.where(ProductionOrder.reference.in_(order_references))
        orders = sorted(session.scalars(query).all(), key=lambda row: _order_sort_key(run, row))
        revision_ids = {revision.id for revision in _execution_revisions(session, run)}
        if any(order.plan_revision_id not in revision_ids for order in orders):
            raise ValueError("production order plan revision does not match execution lineage")
        if order_references and len(orders) != len(set(order_references)):
            raise ValueError("one or more requested production order references do not exist in this run")
        order_ids = session.scalars(select(ProductionOrderPegging.order_id).join(
            ProductionOrder, ProductionOrder.id == ProductionOrderPegging.production_order_id
        ).where(ProductionOrder.execution_run_id == run.id).distinct().order_by(
            ProductionOrderPegging.order_id)).all()
        _lock_sales_order_lineage(session, run.sales_order_run_id, order_ids)
        commitments = _released_commitments(session, run, as_of)
        created_reservations = 0
        release_count = 0
        blocked_counts: dict[str, int] = defaultdict(int)
        capacity_snapshot = capacity_commitment_snapshot(session, run.name, as_of)
        before_quantity_hash, before_value_hash, movement_max_before = _physical_snapshot_hashes(
            session, inventory_run.run_key, as_of,
        )
        for order in orders:
            status = _order_status_at(session, order, as_of)
            if status == "cancelled":
                continue
            if status == "released":
                continue
            if order.plan_revision_id != active_revision.id:
                _append_order_event(
                    session, run, order, as_of, "resource_blocked",
                    "plan_revision_superseded", "release_assessment",
                    {"active_revision_number": active_revision.revision_number},
                )
                blocked_counts["resource_blocked"] += 1
                continue
            if active_revision.revision_number > 1:
                _append_order_event(
                    session, run, order, as_of, "resource_blocked",
                    backend_capability["reason"], "release_assessment",
                    {
                        "backend": backend_capability["backend"],
                        "backend_certified": backend_capability["backend_certified"],
                        "safety_gate_active": backend_capability["safety_gate_active"],
                    },
                )
                blocked_counts["resource_blocked"] += 1
                continue
            unresolved = capacity_snapshot["unresolved_elapsed_commitments"]
            if unresolved:
                _append_order_event(
                    session, run, order, as_of, "resource_blocked",
                    "unresolved_elapsed_capacity_commitments", "release_assessment",
                    {
                        "unresolved_segment_count": len(unresolved),
                        "production_orders": sorted({
                            row["production_order_reference"] for row in unresolved
                        }),
                    },
                )
                blocked_counts["resource_blocked"] += 1
                continue
            if order.planned_start_at.date() < as_of:
                _append_order_event(
                    session, run, order, as_of, "resource_blocked",
                    "source_schedule_expired_replanning_required", "release_assessment",
                    {"planned_start": order.planned_start_at.date().isoformat()},
                )
                blocked_counts["resource_blocked"] += 1
                continue
            if (order.planned_start_at.date() - as_of).days > run.release_window_days:
                _append_order_event(
                    session, run, order, as_of, "awaiting_release",
                    "outside_release_window", "release_assessment",
                    {"planned_start": order.planned_start_at.date().isoformat()},
                )
                blocked_counts["awaiting_release"] += 1
                continue
            commercial_reasons = _commercial_blockers(session, run, order, as_of)
            proposed = dict(commitments)
            pegging = session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == order.id)).all()
            for link in pegging:
                proposed[link.order_line_id] = proposed.get(link.order_line_id, ZERO) + link.allocated_good_quantity
            affected = {link.order_line_id for link in pegging}
            proposed_excess = _commitment_excess(
                session, {line_id: proposed[line_id] for line_id in affected}, as_of,
            )
            if proposed_excess:
                commercial_reasons.append("aggregate_demand_exceeded_replanning_required")
            if commercial_reasons:
                _append_order_event(
                    session, run, order, as_of, "commercially_blocked",
                    "commercial_or_credit_eligibility_failed", "release_assessment",
                    {"reason_codes": commercial_reasons, "excess_commitments": proposed_excess},
                )
                blocked_counts["commercially_blocked"] += 1
                continue
            allocation, shortages = _allocate_requirements(
                session, run, order, as_of, config,
            )
            if shortages:
                _append_order_event(
                    session, run, order, as_of, "material_blocked",
                    "physical_material_unavailable", "release_assessment",
                    {"shortages": shortages},
                )
                blocked_counts["material_blocked"] += 1
                continue
            if not allocation:
                raise ValueError(f"{order.reference} has no reservable physical material requirements")
            reservation_count = 0
            for requirement, item, candidate, quantity in allocation:
                key = f"PRODUCTION-ORDER:{run.id}:{order.reference}:REQ:{requirement.id}:LOC:{candidate['location_code']}"
                location_id = session.scalar(select(InventoryLocation.id).join(
                    InventoryWarehouse,
                    InventoryWarehouse.id == InventoryLocation.warehouse_id,
                ).where(
                    InventoryLocation.code == candidate["location_code"],
                    InventoryWarehouse.code == candidate["warehouse_code"],
                    InventoryWarehouse.facility_id == requirement.facility_id,
                ))
                if location_id is None:
                    raise ValueError(f"inventory location disappeared: {candidate['location_code']}")
                inventory_reservation_id = reserve_inventory_in_transaction(
                    session,
                    inventory_run.run_key,
                    item.item_code,
                    requirement.facility_id,
                    str(candidate["location_code"]),
                    key,
                    order.reference,
                    quantity,
                    as_of,
                    f"Production material reservation for {order.reference}",
                )
                session.add(ProductionMaterialReservation(
                    execution_run_id=run.id,
                    production_order_id=order.id,
                    requirement_id=requirement.id,
                    inventory_reservation_id=inventory_reservation_id,
                    inventory_item_id=item.id,
                    facility_id=requirement.facility_id,
                    location_id=location_id,
                    reserved_quantity=quantity,
                    reservation_date=as_of,
                    reservation_key=key,
                ))
                reservation_count += 1
            session.flush()
            _append_order_event(
                session, run, order, as_of, "released",
                "physical_material_reserved_and_release_authorized", "release_service",
                {"reservation_count": reservation_count},
            )
            after_quantity_hash, after_value_hash, movement_max_after = _physical_snapshot_hashes(
                session, inventory_run.run_key, as_of,
            )
            session.add(ProductionReleaseAudit(
                execution_run_id=run.id,
                production_order_id=order.id,
                release_date=as_of,
                reservation_count=reservation_count,
                physical_quantity_hash_before=before_quantity_hash,
                physical_quantity_hash_after=after_quantity_hash,
                carrying_value_hash_before=before_value_hash,
                carrying_value_hash_after=after_value_hash,
                inventory_movement_max_id_before=movement_max_before,
                inventory_movement_max_id_after=movement_max_after,
            ))
            created_reservations += reservation_count
            release_count += 1
            commitments = proposed
        session.flush()
        return {
            "run": run.name,
            "as_of": as_of.isoformat(),
            "orders_considered": len(orders),
            "orders_released": release_count,
            "inventory_reservations_created": created_reservations,
            "blocked_counts": dict(sorted(blocked_counts.items())),
            "revised_release_capability": backend_capability,
            "excess_commitments_for_review": _commitment_excess(session, commitments, as_of),
            "inventory_physical_quantity_unchanged": True,
            "inventory_carrying_value_unchanged": True,
        }


def cancel_released_production_order(
    session: Session,
    execution_run_name: str,
    order_reference: str,
    as_of: date,
    reason: str,
) -> dict[str, object]:
    if not reason.strip():
        raise ValueError("production order cancellation requires a reason")
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == execution_run_name
        ).with_for_update())
        if run is None:
            raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        latest_revision = _latest_plan_revision(session, run)
        if as_of < latest_revision.effective_date:
            raise ValueError("cancellation date precedes the latest activated plan revision")
        if latest_revision.revision_number > 1 and as_of == latest_revision.effective_date:
            raise ValueError("cancellation date must follow the latest plan revision effective date")
        if as_of < run.as_of_date or as_of > run.horizon_date:
            raise ValueError("cancellation date is outside the execution run")
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == order_reference,
        ))
        if order is None:
            raise ValueError(f"production order not found in execution run: {order_reference}")
        status = _order_status_at(session, order, as_of)
        if status != "released":
            raise ValueError("only a released, unstarted production order can be cancelled")
        execution_evidence_count = 0
        if inspect(session.get_bind()).has_table(
            ProductionOperationExecutionEvent.__tablename__,
        ):
            execution_evidence_count = session.scalar(select(func.count(
                ProductionOperationExecutionEvent.id,
            )).where(
                ProductionOperationExecutionEvent.production_order_id == order.id,
                ProductionOperationExecutionEvent.effective_at < (
                    datetime.combine(as_of, datetime.max.time())
                ),
            )) or 0
        if execution_evidence_count:
            raise ValueError(
                "production order cancellation is not supported after operation "
                "execution evidence has been recorded"
            )
        material_event_count = 0
        if inspect(session.get_bind()).has_table(
            ProductionMaterialEvent.__tablename__,
        ):
            material_event_count = session.scalar(select(func.count(
                ProductionMaterialEvent.id,
            )).where(
                ProductionMaterialEvent.production_order_id == order.id,
                ProductionMaterialEvent.effective_at < (
                    datetime.combine(as_of, datetime.max.time())
                ),
            )) or 0
        if material_event_count:
            raise ValueError(
                "production order cancellation is not supported after material "
                "issue, custody, consumption or return evidence has been recorded"
            )
        inventory_run = session.get(InventoryRun, run.inventory_run_id)
        if inventory_run is None:
            raise ValueError("execution inventory run is missing")
        links = session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id == order.id
        ).order_by(ProductionMaterialReservation.id)).all()
        released_quantity = ZERO
        for link in links:
            inventory_reservation = session.get(InventoryReservation, link.inventory_reservation_id)
            if inventory_reservation is None:
                raise ValueError("linked inventory reservation is missing")
            events = session.scalars(select(InventoryReservationEvent).where(
                InventoryReservationEvent.reservation_id == inventory_reservation.id,
                InventoryReservationEvent.effective_date <= as_of,
            ).order_by(InventoryReservationEvent.effective_date, InventoryReservationEvent.id)).all()
            active = sum(
                (event.quantity if event.action == "reserve" else -event.quantity for event in events), ZERO
            )
            if active > 0:
                release_inventory_reservation_in_transaction(
                    session,
                    inventory_run.run_key,
                    inventory_reservation.reservation_key,
                    active,
                    as_of,
                    f"PRODUCTION-CANCEL:{run.id}:{order.reference}:{link.id}:{as_of.isoformat()}",
                    reason.strip(),
                )
                released_quantity += active
        _append_order_event(
            session, run, order, as_of, "cancelled",
            "released_unstarted_production_order_cancelled", "authorized_cancellation",
            {"reason": reason.strip(), "released_material_quantity_by_reservation": str(released_quantity)},
        )
        return {
            "run": run.name,
            "production_order": order.reference,
            "as_of": as_of.isoformat(),
            "status": "cancelled",
            "inventory_reservations_released": len(links),
            "released_quantity_by_reservation": str(released_quantity),
        }


def _active_reservation_quantity(
    session: Session, reservation_id: int, as_of: date,
) -> Decimal:
    events = session.scalars(select(InventoryReservationEvent).where(
        InventoryReservationEvent.reservation_id == reservation_id,
        InventoryReservationEvent.effective_date <= as_of,
    ).order_by(InventoryReservationEvent.effective_date, InventoryReservationEvent.id)).all()
    return sum(
        (row.quantity if row.action == "reserve" else -row.quantity for row in events), ZERO
    )


def _plan_revision_report(
    session: Session, run: ManufacturingExecutionRun, as_of: date,
) -> dict[str, object]:
    revisions = _execution_revisions(session, run)
    events = session.scalars(select(ExecutionPlanRevisionEvent).where(
        ExecutionPlanRevisionEvent.execution_run_id == run.id,
        ExecutionPlanRevisionEvent.event_date <= as_of,
    ).order_by(
        ExecutionPlanRevisionEvent.event_date,
        ExecutionPlanRevisionEvent.sequence,
    )).all()
    latest_by_revision: dict[int, ExecutionPlanRevisionEvent] = {}
    for event in events:
        latest_by_revision[event.plan_revision_id] = event
    active_event = events[-1] if events and events[-1].status == "active" else None
    active_revision_number = None
    if active_event is not None:
        active_revision = session.get(ExecutionPlanRevision, active_event.plan_revision_id)
        if active_revision is None:
            raise ValueError("active execution plan revision is missing")
        active_revision_number = active_revision.revision_number
    return {
        "active_revision_number": active_revision_number,
        "plan_revisions": [
            {
                "revision_number": revision.revision_number,
                "mrp_run_id": revision.mrp_run_id,
                "scheduling_run_id": revision.scheduling_run_id,
                "effective_date": revision.effective_date.isoformat(),
                "status_as_of": (
                    "not_yet_effective" if revision.id not in latest_by_revision
                    else latest_by_revision[revision.id].status
                ),
                "input_hash": revision.input_hash,
            }
            for revision in revisions
            if revision.effective_date <= as_of
        ],
        "plan_revision_events": [
            {
                "revision_number": session.get(
                    ExecutionPlanRevision, event.plan_revision_id,
                ).revision_number,
                "event_date": event.event_date.isoformat(),
                "sequence": event.sequence,
                "status": event.status,
                "reason_code": event.reason_code,
            }
            for event in events
        ],
    }


def production_execution_report(
    session: Session, execution_run_name: str, as_of: date,
) -> dict[str, object]:
    run = _execution_run(session, execution_run_name)
    if as_of < run.as_of_date or as_of > run.horizon_date:
        raise ValueError("report date is outside the execution run")
    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
        ProductionOrder.created_date <= as_of,
    ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
    revisions = _execution_revisions(session, run)
    revision_by_id = {revision.id: revision for revision in revisions}
    revision_report = _plan_revision_report(session, run, as_of)
    counts: dict[str, int] = defaultdict(int)
    order_rows: list[dict[str, object]] = []
    blocked: list[dict[str, object]] = []
    for order in orders:
        status = _order_status_at(session, order, as_of)
        counts[status] += 1
        events = session.scalars(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id == order.id,
            ProductionOrderEvent.event_date <= as_of,
        ).order_by(ProductionOrderEvent.event_date, ProductionOrderEvent.sequence)).all()
        latest = events[-1] if events else None
        order_revision = revision_by_id.get(order.plan_revision_id)
        if order_revision is None:
            raise ValueError(f"production order has no valid plan revision: {order.reference}")
        row = {
            "reference": order.reference,
            "plan_revision_number": order_revision.revision_number,
            "plan_revision_effective_date": order_revision.effective_date.isoformat(),
            "status": status,
            "reason_code": None if latest is None else latest.reason_code,
            "product_id": order.product_id,
            "facility_id": order.facility_id,
            "planned_start_quantity": str(order.planned_start_quantity),
            "expected_good_output": str(order.expected_good_output),
            "required_good_output": str(order.required_good_output),
            "unit": session.scalar(select(ProductProfile.unit).where(
                ProductProfile.product_id == order.product_id
            )),
            "planned_start": order.planned_start_at.isoformat(),
            "planned_completion": order.planned_completion_at.isoformat(),
            "requested_delivery_date": order.requested_delivery_date.isoformat(),
            "event_count_as_of": len(events),
        }
        order_rows.append(row)
        if status in {"material_blocked", "commercially_blocked", "resource_blocked"}:
            blocked.append(row)
    requirements = session.execute(select(
        ProductionOrder.reference,
        ProductionMaterialRequirement.requirement_type,
        ProductionMaterialRequirement.material_code,
        ProductionMaterialRequirement.facility_id,
        ProductionMaterialRequirement.unit,
        ProductionMaterialRequirement.base_quantity,
        ProductionMaterialRequirement.scrap_rate,
        ProductionMaterialRequirement.required_quantity,
        ProductionMaterialRequirement.rounding_method,
        ProductionMaterialRequirement.allocation_method,
    ).join(
        ProductionOrder,
        ProductionOrder.id == ProductionMaterialRequirement.production_order_id,
    ).where(
        ProductionOrder.execution_run_id == run.id,
        ProductionOrder.created_date <= as_of,
    ).order_by(ProductionOrder.reference, ProductionMaterialRequirement.sequence)).all()
    requirement_rows = [
        {
            "production_order": row[0],
            "requirement_type": row[1],
            "material_code": row[2],
            "facility_id": row[3],
            "unit": row[4],
            "base_quantity": str(row[5]),
            "scrap_rate": str(row[6]),
            "required_quantity": str(row[7]),
            "rounding_method": row[8],
            "allocation_method": row[9],
        }
        for row in requirements
    ]
    inventory_run = session.get(InventoryRun, run.inventory_run_id)
    if inventory_run is None:
        raise ValueError("execution inventory run is missing")
    stock = inventory_snapshot(session, inventory_run.run_key, as_of)
    active_reservations: dict[tuple[str, int, str], Decimal] = defaultdict(Decimal)
    reservation_rows: list[dict[str, object]] = []
    links = session.scalars(select(ProductionMaterialReservation).where(
        ProductionMaterialReservation.execution_run_id == run.id,
        ProductionMaterialReservation.reservation_date <= as_of,
    ).order_by(ProductionMaterialReservation.production_order_id,
               ProductionMaterialReservation.id)).all()
    for link in links:
        reservation = session.get(InventoryReservation, link.inventory_reservation_id)
        item = session.get(InventoryItem, link.inventory_item_id)
        location = session.get(InventoryLocation, link.location_id)
        if reservation is None or item is None or location is None:
            raise ValueError("persisted production reservation link is incomplete")
        active = _active_reservation_quantity(session, reservation.id, as_of)
        if active > 0:
            key = (item.item_code, link.facility_id, item.unit)
            active_reservations[key] += active
        reservation_rows.append({
            "production_order": session.get(ProductionOrder, link.production_order_id).reference,
            "material_code": item.item_code,
            "facility_id": link.facility_id,
            "warehouse_id": location.warehouse_id,
            "location_code": location.code,
            "unit": item.unit,
            "reserved_quantity": str(link.reserved_quantity),
            "active_quantity_as_of": str(active),
            "reservation_date": link.reservation_date.isoformat(),
            "reservation_key": link.reservation_key,
        })
    return {
        "run": run.name,
        "as_of": as_of.isoformat(),
        "source_schedule_run_id": run.scheduling_run_id,
        "source_mrp_run_id": run.mrp_run_id,
        "inventory_run_id": run.inventory_run_id,
        **revision_report,
        "order_count": len(order_rows),
        "status_counts": dict(sorted(counts.items())),
        "blocked_order_count": len(blocked),
        "orders": order_rows,
        "blocked_orders": blocked,
        "excess_commitments_for_review": _commitment_excess(
            session, _released_commitments(session, run, as_of), as_of),
        "material_requirements": requirement_rows,
        "active_reservations_by_material_facility_unit": [
            {
                "material_code": key[0],
                "facility_id": key[1],
                "unit": key[2],
                "active_reserved_quantity": str(value),
            }
            for key, value in sorted(active_reservations.items())
        ],
        "reservation_links": reservation_rows,
        "inventory_pool_count_as_of": stock["pool_count"],
        "inventory_location_count_as_of": stock["location_count"],
    }


def _reconstruct_material_quantity(
    starting_quantity: Decimal, quantity_per_unit: Decimal, scrap_rate: Decimal, scale: int,
) -> tuple[Decimal, Decimal]:
    if starting_quantity <= 0 or quantity_per_unit <= 0 or not ZERO <= scrap_rate < D(1):
        raise ValueError("invalid frozen material quantity or scrap rate")
    base = starting_quantity * quantity_per_unit
    return base, (base / (D(1) - scrap_rate)).quantize(D(1).scaleb(-scale), rounding=ROUND_CEILING)


def _independent_material_reconstruction(
    session: Session, order: ProductionOrder, batch: ScheduleBatch, config: ExecutionConfig,
) -> tuple[dict, list[tuple]]:
    frozen = json.loads(order.frozen_bom_json)
    if not isinstance(frozen, dict) or not isinstance(frozen.get("requirements"), list):
        raise ValueError("invalid frozen BOM snapshot")
    if (frozen.get("quantity_basis") != "scheduled planned_start_quantity; routing yield is not applied a second time"
            or frozen.get("scrap_convention") != "gross input = base requirement / (1 - scrap rate)"):
        raise ValueError("frozen BOM quantity basis or scrap convention changed")
    bom, source_lines = _effective_bom(session, batch.product_id, batch.scheduled_start_at.date())
    if (frozen["bom_id"], frozen["bom_version"], frozen["effective_from"], frozen["effective_to"]) != (
        bom.id, bom.version, bom.effective_from.isoformat(),
        None if bom.effective_to is None else bom.effective_to.isoformat(),
    ):
        raise ValueError("frozen BOM version differs from effective source")
    entries = frozen["requirements"]
    if len(entries) != len(source_lines):
        raise ValueError("frozen BOM component count differs from source")
    expected = []
    for sequence, ((source, material), entry) in enumerate(zip(source_lines, entries), 1):
        unit = source.unit
        if unit != material.unit:
            raise ValueError("BOM unit differs from material unit; conversion is not supported")
        is_service = any(label in material.category.strip().lower() for label in config.non_inventory_categories)
        item = None
        if not is_service:
            items = session.scalars(select(InventoryItem).where(
                InventoryItem.company_id == order_company_id(session, order),
                InventoryItem.source_type == "material", InventoryItem.material_id == material.id,
            )).all()
            if len(items) != 1:
                raise ValueError("BOM material does not map to exactly one stock item")
            item = items[0]
            if item.unit != unit or item.category not in {"raw_materials", "purchased_components"}:
                raise ValueError("BOM and inventory unit/category mismatch; conversion is not supported")
            if unit == config.countable_unit and not item.countable:
                raise ValueError("countable unit is configured as fractional")
        kind = ("non_inventory_service" if is_service else
                "raw_material" if item.category == "raw_materials" else "purchased_component")
        scale = (0 if unit == config.countable_unit else config.default_fractional_quantity_scale) if item is None else (
            0 if item.countable else item.quantity_scale)
        method = "round_up_to_whole_each" if scale == 0 else f"round_up_to_{scale}_decimal_places"
        base, required = _reconstruct_material_quantity(
            batch.planned_start_quantity, D(source.quantity), D(source.scrap_rate), scale,
        )
        source_fields = {
            "sequence": sequence, "bom_line_id": source.id, "material_id": material.id,
            "material_code": material.code, "inventory_item_id": None if item is None else item.id,
            "inventory_item_code": None if item is None else item.item_code,
            "inventory_category": None if item is None else item.category,
            "requirement_type": kind, "unit": unit,
            "quantity_per_start_unit": str(source.quantity), "scrap_rate": str(source.scrap_rate),
            "base_quantity": str(base), "required_quantity": str(required),
            "rounding_method": method, "allocation_method": "batch_staging",
            "operation_sequence": source.operation_sequence,
        }
        if entry != source_fields:
            raise ValueError(f"frozen BOM component {material.code} differs from independently calculated source")
        operation_id = None
        if source.operation_sequence is not None:
            order_sequence = _production_operation_sequence(
                session, order.product_id, source.operation_sequence,
            )
            operation = session.scalar(select(ProductionOrderOperation).where(
                ProductionOrderOperation.production_order_id == order.id,
                ProductionOrderOperation.sequence == order_sequence,
            ))
            if operation is None:
                raise ValueError("frozen BOM component references a missing production operation")
            operation_id = operation.id
        expected.append((sequence, source.id, material.id, None if item is None else item.id,
                         batch.facility_id, kind, material.code, unit, base, D(source.scrap_rate),
                         required, method, "batch_staging", operation_id))
    return frozen, expected


def order_company_id(session: Session, order: ProductionOrder) -> int:
    run = session.get(ManufacturingExecutionRun, order.execution_run_id)
    if run is None:
        raise ValueError("execution run missing")
    return run.company_id


def validate_production_execution(
    session: Session, execution_run_name: str, as_of: date,
) -> dict[str, object]:
    run = _execution_run(session, execution_run_name)
    violations: list[dict[str, object]] = []

    def issue(code: str, detail: str, reference: str | None = None) -> None:
        violations.append({"code": code, "detail": detail, "production_order": reference})

    if as_of < run.as_of_date or as_of > run.horizon_date:
        raise ValueError("validation date is outside the execution run")
    try:
        plan_revisions = _execution_revisions(session, run)
    except ValueError as exc:
        issue("invalid_plan_revision", str(exc))
        plan_revisions = []
    schedule = session.get(SchedulingRun, run.scheduling_run_id)
    mrp = session.get(MRPRun, run.mrp_run_id)
    inventory_run = session.get(InventoryRun, run.inventory_run_id)
    source_inventory = None if schedule is None else session.get(InventoryRun, schedule.inventory_run_id)
    revision = session.get(ManufacturingRevision, run.manufacturing_revision_id)
    if schedule is None or mrp is None or inventory_run is None or revision is None:
        issue("missing_source_lineage", "execution run references a missing source record")
    else:
        if (
            schedule.mrp_run_id != mrp.id
            or schedule.inventory_run_id != mrp.inventory_run_id
            or schedule.procurement_run_id != run.procurement_run_id
            or schedule.manufacturing_revision_id != revision.id
            or schedule.company_id != run.company_id
            or schedule.company_simulation_run_id != run.company_simulation_run_id
            or inventory_run.company_id != run.company_id
            or inventory_run.run_type == "opening"
            or run.as_of_date < inventory_run.start_date
            or (inventory_run.end_date is not None and run.horizon_date > inventory_run.end_date)
        ):
            issue("source_lineage_mismatch", "execution lineage differs from its immutable source schedule")
        if source_inventory is None or source_inventory.company_id != run.company_id:
            issue("missing_source_inventory", "source schedule inventory is missing or belongs to another company")
        else:
            if (
                source_inventory.run_type == "opening"
                or run.as_of_date < source_inventory.start_date
                or (source_inventory.end_date is not None and run.horizon_date > source_inventory.end_date)
            ):
                issue("invalid_source_inventory_dates",
                      "source schedule inventory does not cover the execution snapshot dates")
        expected_input_hash = _sha((
            schedule.input_hash, mrp.input_hash, run.inventory_run_id,
            run.inventory_baseline_hash, revision.digest, run.as_of_date,
            run.horizon_date, run.config_hash,
        ))
        if expected_input_hash != run.input_hash:
            issue("execution_input_hash_mismatch", "execution input fingerprint does not match stored lineage")
        schedule_validation = validate_schedule(session, schedule.id)
        if not schedule_validation["valid"]:
            issue("invalid_source_schedule", "source schedule has persisted validation violations")
        if master_fingerprint(session, run.company_id) != revision.master_digest:
            issue("manufacturing_master_changed", "current manufacturing masters no longer match frozen revision")
    revision_by_id = {row.id: row for row in plan_revisions}
    schedule_by_revision: dict[int, SchedulingRun] = {}
    batches_by_revision: dict[int, dict[int, ScheduleBatch]] = {}
    active_revision_as_of: ExecutionPlanRevision | None = None
    revision_events = session.scalars(select(ExecutionPlanRevisionEvent).where(
        ExecutionPlanRevisionEvent.execution_run_id == run.id,
    ).order_by(
        ExecutionPlanRevisionEvent.event_date,
        ExecutionPlanRevisionEvent.sequence,
    )).all()
    if plan_revisions:
        expected_event_count = 1 + 2 * (len(plan_revisions) - 1)
        if len(revision_events) != expected_event_count:
            issue("plan_revision_event_count_mismatch",
                  "revision activation history is incomplete or contains unexpected events")
        for index, plan in enumerate(plan_revisions):
            source_mrp = session.get(MRPRun, plan.mrp_run_id)
            source_schedule = session.get(SchedulingRun, plan.scheduling_run_id)
            if source_mrp is None or source_schedule is None:
                issue("revision_source_missing", "plan revision references a missing MRP run or schedule")
                continue
            schedule_by_revision[plan.id] = source_schedule
            if source_schedule.mrp_run_id != source_mrp.id:
                issue("revision_source_lineage_mismatch",
                      "revision schedule does not reference its recorded MRP source")
            source_batches = session.scalars(select(ScheduleBatch).where(
                ScheduleBatch.schedule_run_id == source_schedule.id,
                ScheduleBatch.schedule_status == "scheduled",
            )).all()
            batches_by_revision[plan.id] = {row.id: row for row in source_batches}
            activation_rows = [
                event for event in revision_events
                if event.plan_revision_id == plan.id and event.status == "active"
            ]
            supersession_rows = [
                event for event in revision_events
                if event.plan_revision_id == plan.id and event.status == "superseded"
            ]
            expected_superseded = index < len(plan_revisions) - 1
            if (
                len(activation_rows) != 1
                or activation_rows[0].event_date != plan.effective_date
                or len(supersession_rows) != int(expected_superseded)
                or (expected_superseded and
                    supersession_rows[0].event_date != plan_revisions[index + 1].effective_date)
            ):
                issue("plan_revision_activation_history_invalid",
                      f"revision {plan.revision_number} activation/supersession dates are inconsistent")
            if any(
                event.plan_revision_id != plan.id
                or event.event_date < run.as_of_date
                or event.event_date > run.horizon_date
                for event in [*activation_rows, *supersession_rows]
            ):
                issue("plan_revision_event_scope_invalid",
                      f"revision {plan.revision_number} has an event outside its execution run dates")
            if plan.revision_number > 1:
                try:
                    source_facts = _revision_source_facts(
                        session, run, source_mrp, source_schedule, plan.effective_date,
                    )
                    expected_hash = _revision_input_hash(
                        run.id, plan.revision_number, plan.predecessor_revision_id,
                        source_mrp, source_schedule, plan.effective_date,
                        source_facts["commitment_snapshot"],
                        source_facts["capacity_snapshot_hash"],
                    )
                    if plan.input_hash != expected_hash:
                        issue("revision_input_hash_mismatch",
                              f"revision {plan.revision_number} fingerprint differs from its sources")
                except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                    issue("revision_commitment_snapshot_invalid",
                          f"revision {plan.revision_number}: {exc}")
        try:
            active_revision_as_of = _active_plan_revision_at(session, run, as_of)
        except ValueError as exc:
            issue("active_plan_revision_invalid", str(exc))
    try:
        config = ExecutionConfig.model_validate_json(run.config_json)
        if digest(canonical_execution_config(config)) != run.config_hash:
            issue("execution_configuration_hash_mismatch", "stored configuration hash does not match contents")
        if config.release_policy != run.release_policy or config.release_window_days != run.release_window_days:
            issue("execution_configuration_projection_mismatch", "run policy fields differ from frozen configuration")
    except (ValidationError, ValueError, TypeError) as exc:
        issue("invalid_execution_configuration", str(exc))
        config = load_execution_config()
    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id,
    ).order_by(ProductionOrder.reference)).all()
    orders_by_revision: dict[int, list[ProductionOrder]] = defaultdict(list)
    for order in orders:
        if order.plan_revision_id in revision_by_id:
            orders_by_revision[order.plan_revision_id].append(order)
    for plan in plan_revisions:
        if plan.effective_date <= as_of:
            expected_batches = batches_by_revision.get(plan.id, {})
            actual_orders = orders_by_revision.get(plan.id, [])
            if len(actual_orders) != len(expected_batches):
                issue("scheduled_batch_order_count_mismatch",
                      f"revision {plan.revision_number} expected {len(expected_batches)} orders "
                      f"but found {len(actual_orders)}")
    if len({row.schedule_batch_id for row in orders}) != len(orders):
        issue("duplicate_schedule_batch_order", "more than one execution order links to a scheduled batch")
    company = session.get(Company, run.company_id)
    for order in orders:
        order_revision = revision_by_id.get(order.plan_revision_id)
        if order_revision is None:
            issue("production_order_revision_mismatch",
                  "production order is not linked to a known plan revision", order.reference)
            continue
        if order.created_date != order_revision.effective_date:
            issue("production_order_effective_date_mismatch",
                  "production order creation date differs from its plan revision effective date",
                  order.reference)
        order_schedule = schedule_by_revision.get(order_revision.id)
        batch = batches_by_revision.get(order_revision.id, {}).get(order.schedule_batch_id)
        if batch is None:
            issue("unknown_schedule_batch", "order does not link to a scheduled source batch", order.reference)
            continue
        expected_pegging = [
            (
                row.order_id, row.order_line_id, row.allocated_good_quantity,
                row.requested_delivery_date, row.commercial_priority,
            )
            for row in session.scalars(select(ScheduleBatchOrderLine).where(
                ScheduleBatchOrderLine.schedule_batch_id == batch.id,
            ).order_by(ScheduleBatchOrderLine.order_line_id))
        ]
        actual_pegging = [
            (
                row.order_id, row.order_line_id, row.allocated_good_quantity,
                row.requested_delivery_date, row.commercial_priority,
            )
            for row in session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == order.id,
            ).order_by(ProductionOrderPegging.order_line_id, ProductionOrderPegging.id))
        ]
        if actual_pegging != expected_pegging:
            issue(
                "commercial_pegging_mismatch",
                "production-order pegging differs from its immutable scheduled batch links",
                order.reference,
            )
        try:
            if company is None:
                raise ValueError("execution company is missing")
            frozen_bom, expected_normalized = _independent_material_reconstruction(
                session, order, batch, config,
            )
            routing, source_operations = _routing_snapshot(session, batch)
            expected_hash = _sha({
                "batch_id": batch.id,
                "schedule_input_hash": order_schedule.input_hash if order_schedule else "",
                "bom": frozen_bom,
                "routing": routing,
                "planned_start_quantity": str(batch.planned_start_quantity),
                "planned_good_output": str(batch.planned_good_output),
            })
            if order.frozen_input_hash != expected_hash:
                issue("frozen_input_hash_mismatch", "frozen BOM/routing inputs do not match source snapshots",
                      order.reference)
            if json.loads(order.frozen_bom_json) != frozen_bom:
                issue("frozen_bom_mismatch", "persisted BOM snapshot differs from effective BOM",
                      order.reference)
            if json.loads(order.frozen_routing_json) != routing:
                issue("frozen_routing_mismatch", "persisted routing snapshot differs from scheduled operations",
                      order.reference)
            if order.planned_start_quantity != batch.planned_start_quantity:
                issue("planned_quantity_mismatch", "production order quantity differs from scheduled batch",
                      order.reference)
            if (
                order.expected_good_output != batch.planned_good_output
                or order.required_good_output != batch.required_good_output
                or order.product_id != batch.product_id
                or order.facility_id != batch.facility_id
                or order.planned_start_at != batch.scheduled_start_at
                or order.planned_completion_at != batch.scheduled_completion_at
                or order.requested_delivery_date != batch.requested_delivery_date
                or order.source_order_references_json != batch.source_order_references_json
            ):
                issue("scheduled_order_projection_mismatch",
                      "persisted production order differs from its scheduled batch", order.reference)
            operation_rows = session.scalars(select(ProductionOrderOperation).where(
                ProductionOrderOperation.production_order_id == order.id,
            ).order_by(ProductionOrderOperation.sequence)).all()
            normalized_operations = [
                (
                    row.sequence, row.operation_code, row.work_centre_id, row.outsourced,
                    row.setup_hours, row.machine_hours, row.labour_hours, row.input_quantity,
                    row.output_quantity, row.yield_fraction, row.planned_start_at,
                    row.planned_completion_at, row.external_lead_days,
                )
                for row in operation_rows
            ]
            expected_operations = [
                (
                    source_op.sequence, source_op.operation_code, source_op.work_centre_id,
                    source_op.outsourced, source_op.setup_hours, source_op.machine_hours,
                    source_op.labour_hours, source_op.input_quantity, source_op.output_quantity,
                    source_op.yield_fraction, source_op.start_at, source_op.end_at,
                    source_op.external_lead_days,
                )
                for source_op in source_operations
            ]
            if normalized_operations != expected_operations:
                issue("scheduled_routing_operation_mismatch",
                      "persisted order operations differ from source schedule operations",
                      order.reference)
            route_input = order.planned_start_quantity
            for operation in operation_rows:
                expected_output = route_input * operation.yield_fraction
                if (abs(operation.input_quantity - route_input) > D("0.000002")
                        or abs(operation.output_quantity - expected_output) > D("0.000002")):
                    issue("routing_yield_mismatch",
                          "operation quantities do not reconcile to starting quantity and yield",
                          order.reference)
                route_input = expected_output
            if operation_rows and abs(route_input - order.expected_good_output) > D("0.000002"):
                issue("routing_final_output_mismatch",
                      "routing yields do not reconcile to expected good output", order.reference)
            material_rows = session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.bom_line_id.is_not(None),
            ).order_by(ProductionMaterialRequirement.sequence)).all()
            normalized = [
                (r.sequence, r.bom_line_id, r.material_id, r.inventory_item_id, r.facility_id,
                 r.requirement_type, r.material_code, r.unit, r.base_quantity, r.scrap_rate,
                 r.required_quantity, r.rounding_method, r.allocation_method, r.operation_id)
                for r in material_rows
            ]
            if normalized != expected_normalized:
                issue("batch_material_requirement_mismatch",
                      "persisted material requirements do not independently reconcile to BOM",
                      order.reference)
            outsourced_requirements = session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type == "outsourced_processing",
            ).order_by(ProductionMaterialRequirement.sequence)).all()
            expected_outsourced = [
                (
                    100000 + source_op.sequence, source_op.operation_code, "operation_units",
                    source_op.input_quantity, source_op.input_quantity,
                )
                for source_op in source_operations if source_op.outsourced
            ]
            actual_outsourced = [
                (
                    row.sequence, row.material_code, row.unit,
                    row.base_quantity, row.required_quantity,
                )
                for row in outsourced_requirements
            ]
            if actual_outsourced != expected_outsourced:
                issue("outsourced_requirement_mismatch",
                      "persisted outsourced-service requirements differ from routing", order.reference)
            pegging = session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == order.id
            ).order_by(ProductionOrderPegging.order_line_id)).all()
            expected_pegging = session.scalars(select(ScheduleBatchOrderLine).where(
                ScheduleBatchOrderLine.schedule_batch_id == batch.id
            ).order_by(ScheduleBatchOrderLine.order_line_id)).all()
            if [
                (p.order_id, p.order_line_id, p.allocated_good_quantity) for p in pegging
            ] != [
                (p.order_id, p.order_line_id, p.allocated_good_quantity) for p in expected_pegging
            ]:
                issue("commercial_pegging_mismatch", "execution order pegging differs from source schedule",
                      order.reference)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            issue("frozen_input_validation_error", str(exc), order.reference)
        status = _order_status_at(session, order, as_of)
        all_events = session.scalars(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id == order.id,
        ).order_by(ProductionOrderEvent.sequence)).all()
        if any(event.event_date > run.horizon_date for event in all_events):
            issue("event_outside_execution_horizon",
                  "production order history contains an event beyond the execution horizon",
                  order.reference)
        if any(event.execution_run_id != run.id for event in all_events):
            issue("event_run_scope_mismatch", "production event belongs to another execution run",
                  order.reference)
        if any(
            later.event_date < earlier.event_date
            for earlier, later in zip(all_events, all_events[1:])
        ):
            issue("nonchronological_order_events", "production events are not chronological", order.reference)
        if all_events and order.status != all_events[-1].status:
            issue("current_status_projection_mismatch",
                  "production order status differs from its latest persisted event", order.reference)
        events = session.scalars(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id == order.id,
            ProductionOrderEvent.event_date <= as_of,
        ).order_by(ProductionOrderEvent.sequence)).all()
        if order_revision.revision_number > 1 and any(
            event_row.status == "released" for event_row in events
        ):
            issue("release_without_capacity_continuity",
                  "a replanned production order was released before capacity continuity was implemented",
                  order.reference)
        if any(event.event_date > as_of for event in events):
            issue("future_event_leaked", "future production event appears in as-of result", order.reference)
        for event_row in events:
            if event_row.event_date < run.as_of_date or event_row.event_date > run.horizon_date:
                issue("event_outside_execution_dates", "production event is outside execution run dates",
                      order.reference)
            if event_row.status == "released":
                lead_days = (order.planned_start_at.date() - event_row.event_date).days
                if lead_days < 0:
                    issue("release_after_planned_start",
                          "released order has an expired planned start and requires replanning",
                          order.reference)
                elif lead_days > run.release_window_days:
                    issue("release_outside_window", "release was made outside the configured release window",
                          order.reference)
        next_revision = next(
            (
                revision_row for revision_row in plan_revisions
                if revision_row.predecessor_revision_id == order_revision.id
            ),
            None,
        )
        released_event_dates: list[date] = []
        for event_row in all_events:
            if event_row.status == "released":
                released_event_dates.append(event_row.event_date)
                if next_revision is not None and next_revision.effective_date <= event_row.event_date:
                    issue(
                        "release_from_superseded_revision",
                        "production order was released on or after its successor revision became effective",
                        order.reference,
                    )
            elif event_row.status == "cancelled":
                if not released_event_dates or event_row.event_date < released_event_dates[-1]:
                    issue(
                        "invalid_production_cancellation_date",
                        "cancellation must follow a recorded release event",
                        order.reference,
                    )
                try:
                    effective_revision = _active_plan_revision_at(
                        session, run, event_row.event_date,
                    )
                    if (
                        effective_revision.revision_number > 1
                        and event_row.event_date < effective_revision.effective_date
                    ):
                        issue(
                            "invalid_production_cancellation_date",
                            "cancellation must follow the active revision effective date",
                            order.reference,
                        )
                except ValueError:
                    issue(
                        "invalid_production_cancellation_date",
                        "cancellation has no active execution-plan revision",
                        order.reference,
                    )
        if next_revision is not None and next_revision.effective_date <= as_of:
            status_at_supersession = _order_status_at(session, order, next_revision.effective_date)
            if status_at_supersession not in {"released", "cancelled"}:
                supersession_event = session.scalar(select(ProductionOrderEvent).where(
                    ProductionOrderEvent.production_order_id == order.id,
                    ProductionOrderEvent.event_date == next_revision.effective_date,
                ).order_by(ProductionOrderEvent.sequence.desc()).limit(1))
                if (
                    supersession_event is None
                    or supersession_event.status != "resource_blocked"
                    or supersession_event.reason_code != "plan_revision_superseded"
                ):
                    issue("superseded_order_still_releasable",
                          "unreleased predecessor order lacks its supersession block",
                          order.reference)
        audits = session.scalars(select(ProductionReleaseAudit).where(
            ProductionReleaseAudit.production_order_id == order.id,
            ProductionReleaseAudit.release_date <= as_of,
        ).order_by(ProductionReleaseAudit.release_date)).all()
        if status == "released" and not audits:
            issue("released_without_audit", "released order has no dated release audit", order.reference)
        released_dates = {
            event_row.event_date for event_row in events if event_row.status == "released"
        }
        audited_dates = {audit.release_date for audit in audits}
        if released_dates != audited_dates:
            issue("release_event_audit_date_mismatch",
                  "release lifecycle events do not match persisted release audits", order.reference)
        if status != "released" and status != "cancelled" and audits:
            issue("audit_without_release", "order status is not released although a release audit exists",
                  order.reference)
        links = session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id == order.id
        ).order_by(ProductionMaterialReservation.id)).all()
        active_by_requirement: dict[int, Decimal] = defaultdict(Decimal)
        reserved_by_requirement: dict[int, Decimal] = defaultdict(Decimal)
        seen_inventory_reservation_ids: set[int] = set()
        for link in links:
            if link.inventory_reservation_id in seen_inventory_reservation_ids:
                issue("duplicate_inventory_reservation_link", "inventory reservation linked more than once",
                      order.reference)
            seen_inventory_reservation_ids.add(link.inventory_reservation_id)
            reservation = session.get(InventoryReservation, link.inventory_reservation_id)
            item = session.get(InventoryItem, link.inventory_item_id)
            location = session.get(InventoryLocation, link.location_id)
            if reservation is None or item is None or location is None:
                issue("incomplete_reservation_link", "reservation link references missing records", order.reference)
                continue
            warehouse = session.get(InventoryWarehouse, location.warehouse_id)
            if (
                reservation.run_id != run.inventory_run_id
                or reservation.item_id != item.id
                or reservation.facility_id != link.facility_id
                or reservation.location_id != location.id
                or reservation.reservation_key != link.reservation_key
                or reservation.source_reference != order.reference
                or warehouse is None or warehouse.facility_id != link.facility_id
            ):
                issue("reservation_scope_mismatch", "inventory reservation is outside its order/run/item/facility",
                      order.reference)
            if location.location_type == "quality_quarantine":
                issue("quarantined_stock_reserved", "quarantined inventory was reserved for production",
                      order.reference)
            if location.location_type not in config.physical_location_types:
                issue("unsupported_reservation_location",
                      "production reservation uses a location type outside the release policy", order.reference)
            requirement = session.get(ProductionMaterialRequirement, link.requirement_id)
            if (
                requirement is None or item.unit != requirement.unit
                or requirement.production_order_id != order.id
                or requirement.inventory_item_id != item.id
                or requirement.facility_id != link.facility_id
            ):
                issue("reservation_unit_mismatch", "reserved material unit differs from frozen requirement",
                      order.reference)
            reserved_by_requirement[link.requirement_id] += link.reserved_quantity
            active = _active_reservation_quantity(session, reservation.id, as_of)
            if active > link.reserved_quantity:
                issue("reservation_event_quantity_mismatch",
                      "active inventory event quantity exceeds linked production reservation",
                      order.reference)
            active_by_requirement[link.requirement_id] += active
        physical_requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(PHYSICAL_REQUIREMENT_TYPES),
        )).all()
        if status == "released":
            for requirement in physical_requirements:
                if active_by_requirement[requirement.id] != requirement.required_quantity:
                    issue("released_order_material_not_fully_reserved",
                          f"{requirement.material_code}: active={active_by_requirement[requirement.id]} "
                          f"required={requirement.required_quantity}", order.reference)
                if reserved_by_requirement[requirement.id] != requirement.required_quantity:
                    issue(
                        "released_order_material_reservation_quantity_mismatch",
                        f"{requirement.material_code}: linked={reserved_by_requirement[requirement.id]} "
                        f"required={requirement.required_quantity}",
                        order.reference,
                    )
            if _commercial_blockers(session, run, order, as_of):
                issue("commercially_ineligible_release",
                      "released order is not commercially/credit eligible as of release report date",
                      order.reference)
        if status == "cancelled":
            for requirement_id, active in active_by_requirement.items():
                if active != 0:
                    issue("cancelled_order_retains_reservation",
                          f"requirement {requirement_id} remains reserved by {active}", order.reference)
        elif status != "released":
            for requirement_id, active in active_by_requirement.items():
                if active != 0:
                    issue("unreleased_order_holds_reservation",
                          f"requirement {requirement_id} is reserved while status is {status}", order.reference)
        for audit in audits:
            if (
                audit.physical_quantity_hash_before != audit.physical_quantity_hash_after
                or audit.carrying_value_hash_before != audit.carrying_value_hash_after
                or audit.inventory_movement_max_id_before != audit.inventory_movement_max_id_after
            ):
                issue("release_changed_physical_inventory",
                      "reservation-only release altered physical quantity/value/movement history",
                      order.reference)
            expected_reservation_count = sum(
                1 for link in links if link.reservation_date == audit.release_date
            )
            if expected_reservation_count != audit.reservation_count:
                issue("release_reservation_count_mismatch",
                      "release audit reservation count differs from linked reservation records",
                      order.reference)
    for excess in _commitment_excess(session, _released_commitments(session, run, as_of), as_of):
        issue("aggregate_commercial_commitment_excess", _json(excess))
    if inventory_run is not None:
        try:
            inventory_snapshot(session, inventory_run.run_key, as_of)
        except ValueError as exc:
            issue("invalid_inventory_as_of", str(exc))
    expected_batch_count = sum(
        len(batches_by_revision.get(plan.id, {}))
        for plan in plan_revisions if plan.effective_date <= as_of
    )
    active_revision_number = (
        None if active_revision_as_of is None else active_revision_as_of.revision_number
    )
    return {
        "run": run.name,
        "as_of": as_of.isoformat(),
        "valid": not violations,
        "active_revision_number": active_revision_number,
        "source_scheduled_batch_count": expected_batch_count,
        "production_order_count": len(orders),
        "additional_releases_authorized": active_revision_number == 1,
        "violations": violations,
    }


def export_production_execution(
    session: Session,
    execution_run_name: str,
    as_of: date,
    output_prefix: str | Path,
) -> dict[str, object]:
    report = production_execution_report(session, execution_run_name, as_of)
    prefix = Path(output_prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    exports = {
        "orders": (prefix.with_name(prefix.name + "-orders.csv"), report["orders"]),
        "blocked": (prefix.with_name(prefix.name + "-blocked.csv"), report["blocked_orders"]),
        "requirements": (prefix.with_name(prefix.name + "-requirements.csv"), report["material_requirements"]),
        "reservations": (prefix.with_name(prefix.name + "-reservations.csv"), report["reservation_links"]),
    }
    for _, (path, rows) in exports.items():
        rows = list(rows)
        fieldnames = list(rows[0]) if rows else ["run", "as_of", "empty"]
        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    return {
        "run": report["run"],
        "as_of": report["as_of"],
        "files": {name: str(path) for name, (path, _) in exports.items()},
    }


def run_production_release_demonstration(
    session: Session,
    schedule_names: dict[str, str],
    as_of: date,
    run_prefix: str = "phase3c5a-execution",
    config: ExecutionConfig | None = None,
) -> dict[str, object]:
    if set(schedule_names) != {"A", "B", "C"}:
        raise ValueError("production release demonstration requires schedule branches A, B and C")
    results: dict[str, object] = {}
    for branch in ("A", "B", "C"):
        schedule = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == schedule_names[branch]
        ))
        if schedule is None:
            raise ValueError(f"source schedule not found for branch {branch}: {schedule_names[branch]}")
        if schedule.as_of_date != as_of:
            raise ValueError(f"branch {branch} schedule as-of date differs from demonstration date")
        credit_run = session.get(CreditRun, schedule.credit_run_id)
        if credit_run is None or credit_run.policy_name != "balanced":
            raise ValueError(f"branch {branch} must reference the balanced credit policy demonstration")
        session.rollback()
        execution_name = f"{run_prefix}-{branch}"
        run_info = create_execution_run(
            session, execution_name, schedule_names[branch], config=config,
        )
        order_info = generate_production_orders(session, execution_name)
        release_info = release_production_orders(session, execution_name, as_of)
        validation = validate_production_execution(session, execution_name, as_of)
        report = production_execution_report(session, execution_name, as_of)
        results[branch] = {
            "execution_run": run_info,
            "order_generation": order_info,
            "release": release_info,
            "validation": validation,
            "status_counts": report["status_counts"],
            "blocked_order_count": report["blocked_order_count"],
            "active_reservations_by_material_facility_unit":
                report["active_reservations_by_material_facility_unit"],
        }
        session.rollback()
    b_report = results["B"]
    b_blocked = b_report["status_counts"].get("material_blocked", 0)
    return {
        "demonstration": "matched A/B/C schedules; inventory branches remain isolated",
        "as_of": as_of.isoformat(),
        "branches": results,
        "procurement_timing_note": (
            "Branch B inventory is evaluated only as of the schedule date. Any later supplier receipts "
            "must be processed at their actual dates and require schedule replanning if original planned "
            "starts have passed; this demonstration does not backdate production release."
        ),
        "branch_b_orders_material_blocked": b_blocked,
        "physical_inventory_mutated": False,
        "production_executed": False,
        "material_consumption_posted": False,
        "accounting_journals_posted": False,
        "valid": all(branch["validation"]["valid"] for branch in results.values()),
    }
