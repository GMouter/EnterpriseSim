import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from enterprisesim.db import make_engine
from enterprisesim.execution.capabilities import revised_release_capability
from enterprisesim.execution.capacity import capacity_commitment_snapshot
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ExecutionPlanRevisionEvent,
    ManufacturingExecutionRun,
    ProductionMaterialRequirement,
    ProductionMaterialReservation,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
    ProductionOrderPegging,
)
from enterprisesim.mrp.models import MRPCommitmentSnapshot, MRPOrderLine, MRPRun
from enterprisesim.execution.service import (
    cancel_released_production_order,
    create_execution_plan_revision,
    generate_production_orders,
    production_execution_report,
    release_production_orders,
    validate_production_execution,
)
from enterprisesim.commercial.order_models import SalesOrder, SalesOrderLine
from enterprisesim.commercial.orders import cancel_order_line, set_credit_status
from enterprisesim.models import Facility
from enterprisesim.manufacturing.models import WorkCentre
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.service import receive_inventory
from enterprisesim.scheduling.models import (
    ScheduleCapacityPeriod,
    ScheduleOperation,
    ScheduleOperationSegment,
    SchedulingRun,
)
from enterprisesim.scheduling.service import validate_schedule
from enterprisesim.mrp.service import plan_mrp
from enterprisesim.scheduling.service import schedule_production
from test_execution_plan_revision import (
    _create_execution_with_horizon,
    _fund_and_release_order,
    _plan_revision_source,
)
from test_mrp import AS_OF, mrp_reference


RUN_NAME = "part3b-integrity"
REVISION_EFFECTIVE_2 = date(2026, 4, 1)


@pytest.fixture(scope="module")
def integrity_reference(
    tmp_path_factory, mrp_reference, sqlite_database_copy, sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("part3b-integrity") / "reference.db"
    sqlite_database_copy(mrp_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    event.listen(
        engine,
        "connect",
        lambda connection, _: connection.execute("PRAGMA busy_timeout=30000"),
    )
    with Session(engine) as session:
        _create_execution_with_horizon(session, RUN_NAME)
    _fund_and_release_order(engine, RUN_NAME)
    with Session(engine) as session:
        _plan_revision_source(session, RUN_NAME, REVISION_EFFECTIVE_2)
    with Session(engine) as session:
        plan_mrp(
            session, f"{RUN_NAME}-mrp-late", "mrp-orders", "mrp-credit",
            "mrp-release-stock", date(2026, 4, 30), date(2026, 4, 30),
            execution_run_name=RUN_NAME,
        )
        schedule_production(
            session, f"{RUN_NAME}-schedule-late", f"{RUN_NAME}-mrp-late",
            date(2026, 4, 30), date(2026, 4, 30),
            execution_run_name=RUN_NAME,
        )
    engine.dispose()
    try:
        yield database_path
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def integrity_engine(
    integrity_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup,
):
    database_path = tmp_path / "part3b.db"
    sqlite_database_copy(integrity_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _activate_revision_two(session):
    return create_execution_plan_revision(
        session, RUN_NAME, f"{RUN_NAME}-mrp-2", f"{RUN_NAME}-schedule-2",
        REVISION_EFFECTIVE_2,
    )


def _issue_codes(result):
    return {row["code"] for row in result["violations"]}


def _fund_pending_order(engine):
    with Session(engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status.not_in(("released", "cancelled")),
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        selected = None
        requirements = []
        for order in orders:
            rows = session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type.in_(
                    ("raw_material", "purchased_component"),
                ),
            )).all()
            if rows:
                selected, requirements = order, rows
                break
        assert selected is not None
        receipts = []
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            location = session.scalar(select(InventoryLocation).join(
                InventoryWarehouse,
                InventoryWarehouse.id == InventoryLocation.warehouse_id,
            ).where(
                InventoryWarehouse.facility_id == requirement.facility_id,
                InventoryLocation.location_type.in_(
                    ("material_storage", "component_storage", "production_staging"),
                ),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            receipts.append((
                item.item_code, requirement.facility_id, location.code,
                requirement.required_quantity,
            ))
        reference = selected.reference
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(engine) as session:
            receive_inventory(
                session, "mrp-release-stock", item_code, facility_id, location_code,
                quantity, Decimal("1"), AS_OF, f"{RUN_NAME}-pending-stock-{index}", "test",
            )
    return reference


def _run_competing(engine, *operations):
    barrier = Barrier(len(operations))

    def run(operation):
        barrier.wait(timeout=30)
        try:
            return operation()
        except (ValueError, RuntimeError) as exc:
            return {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


def _activate_in_new_session(engine):
    with Session(engine) as session:
        return _activate_revision_two(session)


def test_backend_policy_keeps_revisioned_release_disabled():
    for dialect in ("sqlite", "postgresql", "unknown"):
        policy = revised_release_capability(dialect)
        assert policy["release_enabled"] is False
        assert policy["safety_gate_active"] is True
        assert policy["backend_certified"] is False
    assert revised_release_capability("sqlite")["reason"] == (
        "sqlite_integrity_certification_incomplete"
    )


def test_multiple_active_revision_events_are_detected(integrity_engine):
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        first = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
            ExecutionPlanRevision.revision_number == 1,
        ))
        max_sequence = session.scalar(select(func.max(
            ExecutionPlanRevisionEvent.sequence
        )).where(ExecutionPlanRevisionEvent.execution_run_id == run.id))
        session.add(ExecutionPlanRevisionEvent(
            execution_run_id=run.id,
            plan_revision_id=first.id,
            event_date=REVISION_EFFECTIVE_2,
            sequence=max_sequence + 1,
            status="active",
            reason_code="corruption_test",
        ))
        session.flush()
        assert "plan_revision_activation_history_invalid" in _issue_codes(
            validate_production_execution(session, RUN_NAME, REVISION_EFFECTIVE_2)
        )


def test_incorrect_predecessor_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        revision_two = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
            ExecutionPlanRevision.revision_number == 2,
        ))
        session.execute(update(ExecutionPlanRevision).where(
            ExecutionPlanRevision.id == revision_two.id,
        ).values(predecessor_revision_id=None))
        session.flush()
        assert "invalid_plan_revision" in _issue_codes(validate_production_execution(
            session, RUN_NAME, REVISION_EFFECTIVE_2,
        ))


def test_missing_commercial_pegging_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        released_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status == "released",
        ))
        pegging = session.scalar(select(ProductionOrderPegging).where(
            ProductionOrderPegging.production_order_id == released_order.id,
        ))
        session.delete(pegging)
        session.flush()
        assert "commercial_pegging_mismatch" in _issue_codes(validate_production_execution(
            session, RUN_NAME, REVISION_EFFECTIVE_2,
        ))


def test_duplicate_commercial_pegging_is_rejected_by_database(integrity_engine):
    with Session(integrity_engine) as session:
        pegging = session.scalar(select(ProductionOrderPegging))
        session.add(ProductionOrderPegging(
            production_order_id=pegging.production_order_id,
            order_id=pegging.order_id,
            order_line_id=pegging.order_line_id,
            allocated_good_quantity=pegging.allocated_good_quantity,
            requested_delivery_date=pegging.requested_delivery_date,
            commercial_priority=pegging.commercial_priority,
        ))
        with pytest.raises(IntegrityError):
            session.flush()


def test_missing_commercial_commitment_rejects_revision_activation(integrity_engine):
    with Session(integrity_engine) as session:
        snapshot = session.scalar(select(MRPCommitmentSnapshot).where(
            MRPCommitmentSnapshot.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
        ))
        mrp_line = session.scalar(select(MRPOrderLine).where(
            MRPOrderLine.mrp_run_id == snapshot.mrp_run_id,
        ))
        session.delete(mrp_line)
        session.commit()
    with Session(integrity_engine) as session:
        with pytest.raises(ValueError, match="commitment|snapshot|source"):
            _activate_revision_two(session)


def test_duplicate_commercial_commitment_is_rejected_by_database(integrity_engine):
    with Session(integrity_engine) as session:
        line = session.scalar(select(MRPOrderLine))
        session.add(MRPOrderLine(
            mrp_run_id=line.mrp_run_id,
            order_id=line.order_id,
            order_line_id=line.order_line_id,
            customer_id=line.customer_id,
            product_id=line.product_id,
            facility_id=line.facility_id,
            need_date=line.need_date,
            product_type=line.product_type,
            eligibility=line.eligibility,
            credit_status=line.credit_status,
            reason_codes_json=line.reason_codes_json,
            outstanding_quantity=line.outstanding_quantity,
            finished_goods_quantity=line.finished_goods_quantity,
            net_production_quantity=line.net_production_quantity,
            commitment_gbp=line.commitment_gbp,
            supported_standard_cost_gbp=line.supported_standard_cost_gbp,
            indicative_standard_cost_surplus_gbp=line.indicative_standard_cost_surplus_gbp,
            existing_inventory_carrying_value_gbp=line.existing_inventory_carrying_value_gbp,
            incremental_planned_standard_cost_gbp=line.incremental_planned_standard_cost_gbp,
            unsupported_cost_exposure_gbp=line.unsupported_cost_exposure_gbp,
        ))
        with pytest.raises(IntegrityError):
            session.flush()


def test_corrupt_capacity_totals_and_snapshot_fingerprint_are_detected(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        revision_two = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
            ExecutionPlanRevision.revision_number == 2,
        ))
        schedule = session.get(SchedulingRun, revision_two.scheduling_run_id)
        period = session.scalar(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == schedule.id,
            ScheduleCapacityPeriod.committed_hours > 0,
        ).order_by(ScheduleCapacityPeriod.id))
        assert period is not None
        period.committed_hours += Decimal("1")
        schedule.capacity_snapshot_hash = "0" * 64
        session.flush()
        codes = _issue_codes(validate_schedule(session, schedule.id))
        assert "stale_capacity_snapshot" in codes
        assert codes & {
            "duplicate_capacity_allocations",
            "missing_carried_forward_commitments",
            "incorrect_cancelled_commitment_treatment",
            "stale_capacity_snapshot",
        }


@pytest.mark.parametrize("resource_type", ["machine", "labour"])
def test_corrupt_machine_and_labour_commitments_are_detected(integrity_engine, resource_type):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        revision_two = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
            ExecutionPlanRevision.revision_number == 2,
        ))
        schedule = session.get(SchedulingRun, revision_two.scheduling_run_id)
        period = session.scalar(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == schedule.id,
            ScheduleCapacityPeriod.resource_type == resource_type,
            ScheduleCapacityPeriod.committed_hours > 0,
        ).order_by(ScheduleCapacityPeriod.id))
        assert period is not None
        period.committed_hours += Decimal("1")
        session.flush()
        assert "stale_capacity_snapshot" in _issue_codes(
            validate_schedule(session, schedule.id)
        )


@pytest.mark.parametrize("load_field", ["machine_load_hours", "labour_load_hours"])
def test_corrupt_carried_forward_load_is_independently_reconstructed(
    integrity_engine, load_field,
):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        revision = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
            ExecutionPlanRevision.revision_number == 2,
        ))
        schedule = session.get(SchedulingRun, revision.scheduling_run_id)
        saved = json.loads(schedule.capacity_snapshot_json)
        assert saved["commitments"]
        row = saved["commitments"][0]
        row[load_field] = str(Decimal(row[load_field]) + Decimal("1"))
        schedule.capacity_snapshot_json = json.dumps(saved, sort_keys=True, separators=(",", ":"))
        session.flush()
        codes = _issue_codes(validate_schedule(session, schedule.id))
        assert "missing_carried_forward_commitments" in codes
        assert "stale_capacity_snapshot" in codes


def test_duplicate_carried_forward_capacity_allocation_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        revision = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
            ExecutionPlanRevision.revision_number == 2,
        ))
        schedule = session.get(SchedulingRun, revision.scheduling_run_id)
        saved = json.loads(schedule.capacity_snapshot_json)
        saved["commitments"].append(dict(saved["commitments"][0]))
        schedule.capacity_snapshot_json = json.dumps(saved, sort_keys=True, separators=(",", ":"))
        session.flush()
        assert "duplicate_capacity_allocations" in _issue_codes(
            validate_schedule(session, schedule.id)
        )


def test_missing_operation_segment_invalidates_capacity_projection(integrity_engine):
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        released_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status == "released",
        ))
        segment = session.scalar(select(ScheduleOperationSegment).join(
            ScheduleOperation,
            ScheduleOperationSegment.operation_id == ScheduleOperation.id,
        ).where(
            ScheduleOperation.schedule_batch_id == released_order.schedule_batch_id,
            or_(
                ScheduleOperationSegment.machine_load_hours > 0,
                ScheduleOperationSegment.labour_load_hours > 0,
            ),
        ))
        assert segment is not None
        session.delete(segment)
        session.flush()
        with pytest.raises(ValueError, match="segment|workload|reconcile"):
            capacity_commitment_snapshot(session, RUN_NAME, REVISION_EFFECTIVE_2)


def test_duplicate_operation_segment_is_rejected_by_database(integrity_engine):
    with Session(integrity_engine) as session:
        segment = session.scalar(select(ScheduleOperationSegment))
        session.add(ScheduleOperationSegment(
            operation_id=segment.operation_id,
            sequence=segment.sequence,
            segment_type=segment.segment_type,
            start_at=segment.start_at,
            end_at=segment.end_at,
            machine_load_hours=segment.machine_load_hours,
            labour_load_hours=segment.labour_load_hours,
        ))
        with pytest.raises(IntegrityError):
            session.flush()


def test_invalid_facility_and_work_centre_identities_are_detected(integrity_engine):
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status == "released",
        ))
        other_facility = session.scalar(select(Facility).where(
            Facility.id != order.facility_id,
        ))
        assert other_facility is not None
        order.facility_id = other_facility.id
        session.flush()
        with pytest.raises(ValueError, match="facility|source|lineage"):
            capacity_commitment_snapshot(session, RUN_NAME, REVISION_EFFECTIVE_2)


def test_incorrect_work_centre_identity_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status == "released",
        ))
        operation = session.scalar(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id == order.id,
            ProductionOrderOperation.work_centre_id.is_not(None),
        ))
        other_centre = session.scalar(select(WorkCentre).where(
            WorkCentre.id != operation.work_centre_id,
        ))
        assert operation is not None and other_centre is not None
        operation.work_centre_id = other_centre.id
        session.flush()
        with pytest.raises(ValueError, match="work centre|workload|schedule"):
            capacity_commitment_snapshot(session, RUN_NAME, REVISION_EFFECTIVE_2)


def test_invalid_release_from_superseded_revision_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status != "released",
            ProductionOrder.status != "cancelled",
        ).order_by(ProductionOrder.reference))
        assert order is not None
        order.status = "released"
        next_sequence = session.scalar(select(func.max(
            ProductionOrderEvent.sequence
        )).where(ProductionOrderEvent.production_order_id == order.id)) + 1
        session.add(ProductionOrderEvent(
            execution_run_id=run.id,
            production_order_id=order.id,
            event_date=REVISION_EFFECTIVE_2,
            sequence=next_sequence,
            status="released",
            reason_code="corruption_test",
            source="corruption_test",
            detail_json="{}",
            idempotency_key=f"part3b-invalid-release-{order.id}",
        ))
        session.flush()
        assert "release_from_superseded_revision" in _issue_codes(
            validate_production_execution(session, RUN_NAME, REVISION_EFFECTIVE_2)
        )


def test_excessive_material_reservation_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        link = session.scalar(select(ProductionMaterialReservation))
        requirement = session.get(ProductionMaterialRequirement, link.requirement_id)
        link.reserved_quantity = requirement.required_quantity + Decimal("1")
        session.flush()
        assert "released_order_material_reservation_quantity_mismatch" in _issue_codes(
            validate_production_execution(session, RUN_NAME, AS_OF)
        )


def test_missing_material_reservation_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        link = session.scalar(select(ProductionMaterialReservation))
        session.delete(link)
        session.flush()
        assert "released_order_material_not_fully_reserved" in _issue_codes(
            validate_production_execution(session, RUN_NAME, AS_OF)
        )


def test_invalid_production_cancellation_date_is_detected(integrity_engine):
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.status == "released",
        ))
        release_event = session.scalar(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id == order.id,
            ProductionOrderEvent.status == "released",
        ))
        next_sequence = session.scalar(select(func.max(
            ProductionOrderEvent.sequence
        )).where(ProductionOrderEvent.production_order_id == order.id)) + 1
        session.add(ProductionOrderEvent(
            execution_run_id=run.id,
            production_order_id=order.id,
            event_date=release_event.event_date - timedelta(days=1),
            sequence=next_sequence,
            status="cancelled",
            reason_code="corruption_test",
            source="corruption_test",
            detail_json="{}",
            idempotency_key=f"part3b-invalid-cancellation-{order.id}",
        ))
        order.status = "cancelled"
        session.flush()
        codes = _issue_codes(validate_production_execution(
            session, RUN_NAME, release_event.event_date,
        ))
        assert "invalid_production_cancellation_date" in codes


def test_elapsed_released_operations_are_not_assumed_complete(integrity_engine):
    with Session(integrity_engine) as session:
        elapsed = capacity_commitment_snapshot(session, RUN_NAME, date(2026, 4, 30))
        assert elapsed["unresolved_elapsed_commitments"]


def test_validator_detects_elapsed_commitment_marked_as_resolved(integrity_engine):
    with Session(integrity_engine) as session:
        schedule = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == f"{RUN_NAME}-schedule-late",
        ))
        saved = json.loads(schedule.capacity_snapshot_json)
        elapsed = next(
            row for row in saved["commitments"]
            if row["unresolved_elapsed_commitment"]
        )
        elapsed["unresolved_elapsed_commitment"] = False
        fingerprint_body = {
            key: value for key, value in saved.items() if key != "fingerprint"
        }
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_body, sort_keys=True, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        saved["fingerprint"] = fingerprint
        schedule.capacity_snapshot_json = json.dumps(
            saved, sort_keys=True, separators=(",", ":"), default=str,
        )
        schedule.capacity_snapshot_hash = fingerprint
        session.flush()
        assert "incorrect_elapsed_commitment_treatment" in _issue_codes(
            validate_schedule(session, schedule.id)
        )


def test_duplicate_reservation_link_is_rejected_by_database(integrity_engine):
    with Session(integrity_engine) as session:
        link = session.scalar(select(ProductionMaterialReservation))
        session.add(ProductionMaterialReservation(
            execution_run_id=link.execution_run_id,
            production_order_id=link.production_order_id,
            requirement_id=link.requirement_id,
            inventory_reservation_id=link.inventory_reservation_id,
            inventory_item_id=link.inventory_item_id,
            facility_id=link.facility_id,
            location_id=link.location_id,
            reserved_quantity=link.reserved_quantity,
            reservation_date=link.reservation_date,
            reservation_key=f"part3b-duplicate-{link.id}",
        ))
        with pytest.raises(IntegrityError):
            session.flush()


def test_order_generation_replay_is_idempotent(integrity_engine):
    with Session(integrity_engine) as session:
        before = production_execution_report(session, RUN_NAME, AS_OF)
    with Session(integrity_engine) as session:
        first = generate_production_orders(session, RUN_NAME)
        second = generate_production_orders(session, RUN_NAME)
        assert first["idempotent_replay"]
        assert second["idempotent_replay"]
    with Session(integrity_engine) as session:
        after = production_execution_report(session, RUN_NAME, AS_OF)
        assert after["order_count"] == before["order_count"]


def test_revision_two_release_policy_blocks_sqlite(integrity_engine):
    with Session(integrity_engine) as session:
        _activate_revision_two(session)
        result = release_production_orders(session, RUN_NAME, REVISION_EFFECTIVE_2)
        assert result["orders_released"] == 0
        assert result["revised_release_capability"]["release_enabled"] is False
        assert result["revised_release_capability"]["reason"] == (
            "sqlite_integrity_certification_incomplete"
        )


def test_competing_revision_activations_have_one_persisted_winner(integrity_engine):
    results = _run_competing(
        integrity_engine,
        lambda: _activate_in_new_session(integrity_engine),
        lambda: _activate_in_new_session(integrity_engine),
    )
    assert sum("revision_number" in result for result in results) == 1
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        revisions = session.scalars(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
        )).all()
        assert [row.revision_number for row in revisions] == [1, 2]
        assert validate_production_execution(
            session, RUN_NAME, REVISION_EFFECTIVE_2,
        )["active_revision_number"] == 2


def test_revision_activation_racing_release_never_authorizes_both(integrity_engine):
    reference = _fund_pending_order(integrity_engine)

    def release():
        with Session(integrity_engine) as session:
            return release_production_orders(
                session, RUN_NAME, REVISION_EFFECTIVE_2, order_references=[reference],
            )

    results = _run_competing(
        integrity_engine,
        lambda: _activate_in_new_session(integrity_engine),
        release,
    )
    activated = any("revision_number" in result for result in results)
    released = any(result.get("orders_released") == 1 for result in results)
    assert not (activated and released)
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == reference,
        ))
        if activated:
            assert order.status != "released"
        else:
            assert order.status == "released"


def test_revision_activation_racing_production_cancellation_is_serialized(integrity_engine):
    with Session(integrity_engine) as session:
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
            ProductionOrder.status == "released",
        ))
        reference = order.reference

    def cancel():
        with Session(integrity_engine) as session:
            return cancel_released_production_order(
                session, RUN_NAME, reference, REVISION_EFFECTIVE_2,
                "Part 3B concurrency test",
            )

    results = _run_competing(
        integrity_engine,
        lambda: _activate_in_new_session(integrity_engine),
        cancel,
    )
    activated = any("revision_number" in result for result in results)
    cancelled = any(result.get("status") == "cancelled" for result in results)
    assert not (activated and cancelled)
    with Session(integrity_engine) as session:
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.reference == reference,
        ))
        assert (order.status == "released") is activated
        assert (order.status == "cancelled") is cancelled


def test_revision_activation_racing_credit_change_preserves_snapshot_lineage(integrity_engine):
    with Session(integrity_engine) as session:
        pegging = session.scalar(select(ProductionOrderPegging))
        order = session.get(SalesOrder, pegging.order_id)
        order_reference = order.reference

    def change_credit():
        with Session(integrity_engine) as session:
            set_credit_status(
                session, "mrp-orders", order_reference, "on_hold",
                REVISION_EFFECTIVE_2, "Part 3B concurrency test",
            )
            return {"credit_changed": True}

    results = _run_competing(
        integrity_engine,
        lambda: _activate_in_new_session(integrity_engine),
        change_credit,
    )
    activated = any("revision_number" in result for result in results)
    changed = any(result.get("credit_changed") for result in results)
    assert not (activated and changed)
    with Session(integrity_engine) as session:
        revisions = session.scalars(select(ExecutionPlanRevision).join(
            ManufacturingExecutionRun,
            ManufacturingExecutionRun.id == ExecutionPlanRevision.execution_run_id,
        ).where(ManufacturingExecutionRun.name == RUN_NAME)).all()
        assert (len(revisions) == 2) is activated


def test_revision_activation_racing_commercial_cancellation_is_serialized(integrity_engine):
    with Session(integrity_engine) as session:
        pegging = session.scalar(select(ProductionOrderPegging))
        order = session.get(SalesOrder, pegging.order_id)
        line = session.get(SalesOrderLine, pegging.order_line_id)
        order_reference, sku = order.reference, line.sku

    def cancel_line():
        with Session(integrity_engine) as session:
            cancel_order_line(
                session, "mrp-orders", order_reference, sku,
                REVISION_EFFECTIVE_2, 1, "Part 3B concurrency test",
            )
            return {"commercially_cancelled": True}

    results = _run_competing(
        integrity_engine,
        lambda: _activate_in_new_session(integrity_engine),
        cancel_line,
    )
    activated = any("revision_number" in result for result in results)
    cancelled = any(result.get("commercially_cancelled") for result in results)
    assert not (activated and cancelled)
    with Session(integrity_engine) as session:
        revisions = session.scalars(select(ExecutionPlanRevision).join(
            ManufacturingExecutionRun,
            ManufacturingExecutionRun.id == ExecutionPlanRevision.execution_run_id,
        ).where(ManufacturingExecutionRun.name == RUN_NAME)).all()
        assert (len(revisions) == 2) is activated


def test_concurrent_order_generation_is_idempotent(integrity_engine):
    def generate():
        with Session(integrity_engine) as session:
            return generate_production_orders(session, RUN_NAME)

    results = _run_competing(integrity_engine, generate, generate)
    assert all(result["idempotent_replay"] for result in results)
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
        )).all()
        assert len(orders) == production_execution_report(
            session, RUN_NAME, AS_OF,
        )["order_count"]


def test_mrp_commitment_snapshot_races_cancellation_without_authorizing_stale_data(
    integrity_engine,
):
    with Session(integrity_engine) as session:
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
            ProductionOrder.status == "released",
        ))
        order_reference = order.reference

    def create_mrp_snapshot():
        with Session(integrity_engine) as session:
            return plan_mrp(
                session, f"{RUN_NAME}-mrp-race", "mrp-orders", "mrp-credit",
                "mrp-release-stock", REVISION_EFFECTIVE_2, date(2026, 4, 30),
                execution_run_name=RUN_NAME,
            )

    def cancel():
        with Session(integrity_engine) as session:
            return cancel_released_production_order(
                session, RUN_NAME, order_reference, REVISION_EFFECTIVE_2,
                "MRP snapshot concurrency test",
            )

    results = _run_competing(integrity_engine, create_mrp_snapshot, cancel)
    assert any("mrp_run" in result or "run" in result for result in results)
    assert any(result.get("status") == "cancelled" for result in results)
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        mrp = session.scalar(select(MRPRun).where(
            MRPRun.name == f"{RUN_NAME}-mrp-race",
        ))
        snapshot_run = session.scalar(select(MRPCommitmentSnapshot).where(
            MRPCommitmentSnapshot.execution_run_id == run.id,
            MRPCommitmentSnapshot.mrp_run_id == mrp.id,
        ))
        saved = json.loads(snapshot_run.snapshot_json)
        current = production_commitments(session, RUN_NAME, REVISION_EFFECTIVE_2)
        is_current = saved == current
    with Session(integrity_engine) as session:
        schedule_production(
            session, f"{RUN_NAME}-mrp-race-schedule",
            f"{RUN_NAME}-mrp-race", REVISION_EFFECTIVE_2, date(2026, 4, 30),
            execution_run_name=RUN_NAME,
        )
    with Session(integrity_engine) as session:
        if is_current:
            result = create_execution_plan_revision(
                session, RUN_NAME, f"{RUN_NAME}-mrp-race",
                f"{RUN_NAME}-mrp-race-schedule", REVISION_EFFECTIVE_2,
            )
            assert result["revision_number"] == 2
        else:
            with pytest.raises(ValueError, match="MRP commitment snapshot is stale"):
                create_execution_plan_revision(
                    session, RUN_NAME, f"{RUN_NAME}-mrp-race",
                    f"{RUN_NAME}-mrp-race-schedule", REVISION_EFFECTIVE_2,
                )


def test_capacity_snapshot_races_cancellation_and_detects_stale_schedule(integrity_engine):
    with Session(integrity_engine) as session:
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id
            == select(ManufacturingExecutionRun.id).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ).scalar_subquery(),
            ProductionOrder.status == "released",
        ))
        order_reference = order.reference

    def create_schedule():
        with Session(integrity_engine) as session:
            return schedule_production(
                session, f"{RUN_NAME}-capacity-race-schedule",
                f"{RUN_NAME}-mrp-2", REVISION_EFFECTIVE_2, date(2026, 4, 30),
                execution_run_name=RUN_NAME,
            )

    def cancel():
        with Session(integrity_engine) as session:
            return cancel_released_production_order(
                session, RUN_NAME, order_reference, REVISION_EFFECTIVE_2,
                "Capacity snapshot concurrency test",
            )

    results = _run_competing(integrity_engine, create_schedule, cancel)
    assert any("schedule_run" in result or "run" in result for result in results)
    assert any(result.get("status") == "cancelled" for result in results)
    with Session(integrity_engine) as session:
        schedule = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == f"{RUN_NAME}-capacity-race-schedule",
        ))
        validation = validate_schedule(session, schedule.id)
        current = capacity_commitment_snapshot(session, RUN_NAME, REVISION_EFFECTIVE_2)
        saved = json.loads(schedule.capacity_snapshot_json)
        if saved != current:
            assert "stale_capacity_snapshot" in _issue_codes(validation)


def test_revision_activation_rolls_back_partial_event_mutations(integrity_engine, monkeypatch):
    import enterprisesim.execution.service as execution_service

    original_append = execution_service._append_revision_event

    def fail_before_activation_event(session, run, revision, effective_date, status, reason):
        if status == "active":
            raise RuntimeError("injected activation failure")
        return original_append(session, run, revision, effective_date, status, reason)

    monkeypatch.setattr(execution_service, "_append_revision_event", fail_before_activation_event)
    with Session(integrity_engine) as session:
        with pytest.raises(RuntimeError, match="injected"):
            _activate_revision_two(session)
    with Session(integrity_engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == RUN_NAME,
        ))
        revisions = session.scalars(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
        )).all()
        events = session.scalars(select(ExecutionPlanRevisionEvent).where(
            ExecutionPlanRevisionEvent.execution_run_id == run.id,
        )).all()
        assert len(revisions) == 1
        assert [(row.status, row.plan_revision_id) for row in events] == [
            ("active", revisions[0].id),
        ]


def test_activation_retries_cleanly_after_sqlite_writer_lock_contention(integrity_engine):
    contender_engine = create_engine(
        integrity_engine.url,
        connect_args={"timeout": 0},
    )
    event.listen(
        contender_engine,
        "connect",
        lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
    )
    blocker = integrity_engine.connect()
    blocker.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        with Session(contender_engine) as session:
            with pytest.raises(OperationalError, match="locked"):
                _activate_revision_two(session)
        with Session(integrity_engine) as session:
            run = session.scalar(select(ManufacturingExecutionRun).where(
                ManufacturingExecutionRun.name == RUN_NAME,
            ))
            assert session.scalar(select(func.count(ExecutionPlanRevision.id)).where(
                ExecutionPlanRevision.execution_run_id == run.id,
            )) == 1
            assert session.scalar(select(func.count(
                ExecutionPlanRevisionEvent.id
            )).where(ExecutionPlanRevisionEvent.execution_run_id == run.id)) == 1
    finally:
        blocker.rollback()
        blocker.close()
    try:
        with Session(contender_engine) as session:
            result = _activate_revision_two(session)
            assert result["revision_number"] == 2
    finally:
        contender_engine.dispose()
