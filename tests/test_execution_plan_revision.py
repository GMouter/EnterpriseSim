import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from enterprisesim.execution.models import (
    ExecutionPlanRevision, ExecutionPlanRevisionEvent, ManufacturingExecutionRun,
    ProductionMaterialRequirement, ProductionMaterialReservation, ProductionOrder,
    ProductionOrderEvent, ProductionOrderPegging,
)
from enterprisesim.db import make_engine
from enterprisesim.execution.capacity import capacity_commitment_snapshot
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.execution.service import (
    cancel_released_production_order, create_execution_plan_revision, create_execution_run,
    generate_production_orders, production_execution_report, release_production_orders,
    validate_production_execution,
)
from enterprisesim.cli import main
from enterprisesim.commercial.order_models import OrderRun, SalesOrder, SalesOrderEvent
from enterprisesim.commercial.orders import set_credit_status
from enterprisesim.inventory.models import (
    InventoryItem, InventoryLocation, InventoryRun, InventoryWarehouse,
)
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.inventory.service import OPENING_RUN_KEY, receive_inventory
from enterprisesim.mrp.models import MRPCommitmentSnapshot, MRPRun
from enterprisesim.mrp.service import plan_mrp
from enterprisesim.scheduling.models import (
    ScheduleCapacityPeriod, ScheduleOperation, ScheduleOperationSegment, SchedulingRun,
)
from enterprisesim.scheduling.service import (
    schedule_production,
    schedule_report,
    validate_schedule,
)
from test_mrp import AS_OF, HORIZON, _plan, mrp_ready, mrp_reference


REVISION_HORIZON = date(2026, 4, 30)
REVISION_EFFECTIVE = date(2026, 4, 1)


def _migration(connection, direction, revision):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    getattr(command, direction)(config, revision)


def _create_execution_with_horizon(session, run_name):
    plan_mrp(
        session, f"{run_name}-mrp-1", "mrp-orders", "mrp-credit", "mrp-release-stock",
        AS_OF, REVISION_HORIZON,
    )
    schedule_production(
        session, f"{run_name}-schedule-1", f"{run_name}-mrp-1", AS_OF, REVISION_HORIZON,
    )
    create_execution_run(
        session, run_name, f"{run_name}-schedule-1", release_window_days=90,
    )
    generated = generate_production_orders(session, run_name)
    assert generated["production_orders_created"] > 0


def _fund_and_release_order(engine, run_name):
    with Session(engine) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == run_name,
        ))
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        selected = None
        requirements = []
        for order in orders:
            candidate = session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type.in_(
                    ["raw_material", "purchased_component"],
                ),
            )).all()
            if candidate:
                selected, requirements = order, candidate
                break
        assert selected is not None
        receipts = []
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
                InventoryWarehouse.facility_id == requirement.facility_id,
                InventoryLocation.location_type.in_(
                    ["material_storage", "component_storage", "production_staging"],
                ),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert item is not None and location is not None
            receipts.append((
                item.item_code, requirement.facility_id, location.code,
                requirement.required_quantity,
            ))
        reference = selected.reference
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(engine) as session:
            receive_inventory(
                session, "mrp-release-stock", item_code, facility_id, location_code,
                quantity, Decimal("1"), AS_OF, f"{run_name}-stock-{index}", "test",
            )
    with Session(engine) as session:
        result = release_production_orders(session, run_name, AS_OF, order_references=[reference])
        assert result["orders_released"] == 1
        session.commit()
    return reference


def test_initial_revision_and_populated_migration_preserve_orders_and_reservations(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "revision-source", "mrp-release-stock")
        schedule_production(session, "revision-schedule", "revision-source", AS_OF, HORIZON)
        create_execution_run(session, "revision-execution", "revision-schedule")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "revision-execution"))
        run_id = run.id
        revision = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id))
        assert revision.revision_number == 1
        assert revision.predecessor_revision_id is None
        assert (revision.mrp_run_id, revision.scheduling_run_id, revision.effective_date, revision.input_hash) == (
            run.mrp_run_id, run.scheduling_run_id, run.as_of_date, run.input_hash)
        assert revision.creation_source == "execution_run_creation"
        assert revision.created_at is not None
        session.commit()
        assert create_execution_run(session, "revision-execution", "revision-schedule")["idempotent_replay"]
        result = generate_production_orders(session, "revision-execution")
        assert result["production_orders_created"] > 0
        assert generate_production_orders(session, "revision-execution")["idempotent_replay"]
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id).order_by(
            ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        assert all(order.plan_revision_id == revision.id for order in orders)
        first = orders[0]
        order_reference = first.reference
        requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == first.id,
            ProductionMaterialRequirement.requirement_type.in_(["raw_material", "purchased_component"]),
        )).all()
        receipts = []
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
                InventoryWarehouse.facility_id == requirement.facility_id,
                InventoryLocation.location_type.in_(["material_storage", "component_storage", "production_staging"]),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert item is not None and location is not None
            receipts.append((item.item_code, requirement.facility_id, location.code, requirement.required_quantity))
        assert receipts
        session.commit()
        session.add(ExecutionPlanRevision(
            execution_run_id=run.id, revision_number=1, mrp_run_id=run.mrp_run_id,
            scheduling_run_id=run.scheduling_run_id, effective_date=run.as_of_date,
            input_hash=run.input_hash, creation_source="duplicate_test",
        ))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(mrp_ready) as session:
            receive_inventory(session, "mrp-release-stock", item_code, facility_id, location_code,
                              quantity, Decimal("1"), AS_OF, f"revision-stock-{index}", "test")
    with Session(mrp_ready) as session:
        result = release_production_orders(session, "revision-execution", AS_OF, order_references=[order_reference])
        assert result["orders_released"] == 1
        reservations = session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.execution_run_id == run_id)).all()
        assert reservations
        session.commit()
    with mrp_ready.connect() as connection:
        before = {
            table: connection.execute(text(f"SELECT * FROM {table} ORDER BY id")).all()
            for table in (
                "production_order_pegging", "production_order_operations",
                "production_order_events", "production_material_reservations",
                "inventory_reservations", "inventory_reservation_events",
                "execution_plan_revision_events",
            )
        }
        order_columns = [column["name"] for column in inspect(connection).get_columns("production_orders")
                         if column["name"] != "plan_revision_id"]
        columns = ", ".join(order_columns)
        order_rows = connection.execute(text(f"SELECT {columns} FROM production_orders ORDER BY id")).all()
        connection.commit()
        _migration(connection, "downgrade", "c13d7fe12a44")
        connection.commit()
        assert connection.execute(text(f"SELECT {columns} FROM production_orders ORDER BY id")).all() == order_rows
        connection.commit()
        _migration(connection, "upgrade", "head")
        connection.commit()
        assert connection.execute(text(f"SELECT {columns} FROM production_orders ORDER BY id")).all() == order_rows
        for table, rows in before.items():
            assert connection.execute(text(f"SELECT * FROM {table} ORDER BY id")).all() == rows
        assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
        assert any(
            constraint["column_names"] == ["inventory_run_id"]
            for constraint in inspect(connection).get_unique_constraints("manufacturing_execution_runs")
        )
        assert connection.execute(text(
            "SELECT count(*) FROM production_orders o JOIN execution_plan_revisions r "
            "ON o.plan_revision_id = r.id WHERE o.execution_run_id = r.execution_run_id"
        )).scalar_one() == len(order_rows)
        connection.commit()
    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "revision-execution"))
        revision = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id))
        assert revision.creation_source == "migration_backfill"
        assert (revision.mrp_run_id, revision.scheduling_run_id, revision.effective_date, revision.input_hash) == (
            run.mrp_run_id, run.scheduling_run_id, run.as_of_date, run.input_hash)
        assert validate_production_execution(session, "revision-execution", AS_OF)["valid"]
        session.commit()
        assert generate_production_orders(session, "revision-execution")["idempotent_replay"]
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.reference == order_reference))
        order.plan_revision_id = None
        session.flush()
        result = validate_production_execution(session, "revision-execution", AS_OF)
        assert "production_order_revision_mismatch" in {
            violation["code"] for violation in result["violations"]
        }
        session.commit()
        with pytest.raises(ValueError, match="plan revision"):
            release_production_orders(session, "revision-execution", AS_OF, order_references=[order_reference])
        with pytest.raises(ValueError, match="plan revision"):
            generate_production_orders(session, "revision-execution")
        order.plan_revision_id = revision.id
        pegging = session.scalar(select(ProductionOrderPegging).where(
            ProductionOrderPegging.production_order_id == order.id,
        ).order_by(ProductionOrderPegging.id))
        assert pegging is not None
        session.delete(pegging)
        session.flush()
        result = validate_production_execution(session, "revision-execution", AS_OF)
        assert "commercial_pegging_mismatch" in {
            violation["code"] for violation in result["violations"]
        }
        session.rollback()


def _plan_revision_source(session, run_name, effective_date, revision_number=2):
    plan_mrp(
        session, f"{run_name}-mrp-{revision_number}", "mrp-orders", "mrp-credit", "mrp-release-stock",
        effective_date, REVISION_HORIZON, execution_run_name=run_name,
    )
    schedule_production(
        session, f"{run_name}-schedule-{revision_number}",
        f"{run_name}-mrp-{revision_number}",
        effective_date, REVISION_HORIZON, execution_run_name=run_name,
    )


def test_commercial_credit_changes_blocked_or_stale_for_revision(mrp_ready):
    with Session(mrp_ready) as session:
        _create_execution_with_horizon(session, "commercial-revision-freshness")
        order_run = session.scalar(select(OrderRun).where(OrderRun.name == "mrp-orders"))
        commercial_change_date = min(REVISION_EFFECTIVE, order_run.horizon)
        order = session.scalar(select(SalesOrder).join(
            OrderRun, OrderRun.id == SalesOrder.run_id,
        ).where(
            OrderRun.name == "mrp-orders",
            SalesOrder.created_date <= commercial_change_date,
        ).order_by(SalesOrder.reference))
        order_reference = order.reference

    with Session(mrp_ready) as session:
        with pytest.raises(ValueError, match="dated after the latest execution plan revision"):
            set_credit_status(
                session, "mrp-orders", order_reference, "released", AS_OF,
                "same-date change is not allowed",
            )

    with Session(mrp_ready) as session:
        _plan_revision_source(
            session, "commercial-revision-freshness", REVISION_EFFECTIVE,
        )
        session.commit()

    with Session(mrp_ready) as session:
        session.add(SalesOrderEvent(
            order_id=order.id,
            event_date=REVISION_EFFECTIVE,
            event_type="credit_status",
            value="on_hold",
            reason="post-snapshot freshness regression",
        ))
        session.commit()

    with Session(mrp_ready) as session:
        with pytest.raises(ValueError, match="commercial commitment snapshot is stale"):
            create_execution_plan_revision(
                session, "commercial-revision-freshness",
                "commercial-revision-freshness-mrp-2",
                "commercial-revision-freshness-schedule-2",
                REVISION_EFFECTIVE,
            )


def test_dated_revision_preserves_release_history_and_blocks_new_releases(
    mrp_ready, capsys, tmp_path, sqlite_database_copy, sqlite_database_cleanup,
):
    with Session(mrp_ready) as session:
        _create_execution_with_horizon(session, "dated-revision-execution")
    released_reference = _fund_and_release_order(mrp_ready, "dated-revision-execution")

    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "dated-revision-execution",
        ))
        run_id = run.id
        released_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run_id,
            ProductionOrder.reference == released_reference,
        ))
        history_before = [
            (row.id, row.event_date, row.sequence, row.status, row.reason_code,
             row.source, row.detail_json, row.idempotency_key)
            for row in session.scalars(select(ProductionOrderEvent).where(
                ProductionOrderEvent.production_order_id == released_order.id,
            ).order_by(ProductionOrderEvent.sequence)).all()
        ]
        pegging_before = [
            (row.id, row.order_id, row.order_line_id, row.allocated_good_quantity)
            for row in session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == released_order.id,
            ).order_by(ProductionOrderPegging.order_line_id)).all()
        ]
        reservations_before = [
            (row.id, row.requirement_id, row.inventory_reservation_id, row.reserved_quantity,
             row.reservation_date, row.reservation_key)
            for row in session.scalars(select(ProductionMaterialReservation).where(
                ProductionMaterialReservation.production_order_id == released_order.id,
            ).order_by(ProductionMaterialReservation.id)).all()
        ]
        connection = session.connection()
        journal_entries_before = connection.execute(
            text("SELECT * FROM journal_entries ORDER BY id"),
        ).all()
        journal_lines_before = connection.execute(
            text("SELECT * FROM journal_lines ORDER BY id"),
        ).all()
        opening_run_id = session.scalar(select(InventoryRun.id).where(
            InventoryRun.run_key == OPENING_RUN_KEY,
        ))
        opening_movements_before = connection.execute(
            text("SELECT * FROM inventory_movements WHERE run_id = :run_id ORDER BY id"),
            {"run_id": opening_run_id},
        ).all()
        opening_snapshot_before = inventory_snapshot(
            session, OPENING_RUN_KEY, date(2021, 1, 1),
        )
        session.commit()
        _plan_revision_source(session, "dated-revision-execution", REVISION_EFFECTIVE)
        baseline_schedule = schedule_production(
            session, "dated-revision-baseline",
            "dated-revision-execution-mrp-2",
            REVISION_EFFECTIVE, REVISION_HORIZON,
        )
        revision_schedule = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == "dated-revision-execution-schedule-2",
        ))
        assert revision_schedule is not None
        assert validate_schedule(session, revision_schedule.id)["valid"]
        capacity_snapshot = capacity_commitment_snapshot(
            session, "dated-revision-execution", REVISION_EFFECTIVE,
        )
        assert any(
            row["production_order_reference"] == released_reference
            for row in capacity_snapshot["commitments"]
        )
        assert all(
            row["production_order_reference"] == released_reference
            for row in capacity_snapshot["commitments"]
        )
        assert revision_schedule.capacity_snapshot_hash == capacity_snapshot["fingerprint"]
        capacity_report = schedule_report(session, revision_schedule.name)
        baseline_report = schedule_report(session, "dated-revision-baseline")
        assert capacity_report["capacity_snapshot"]["fingerprint"] == capacity_snapshot["fingerprint"]
        assert all(
            Decimal(row["carried_forward_committed_hours"]) == 0
            for row in baseline_report["capacity_by_work_centre_month"]
        )
        assert any(
            Decimal(row["carried_forward_committed_hours"]) > 0
            for row in capacity_report["capacity_by_work_centre_month"]
        )
        assert Decimal(
            capacity_report["capacity_utilisation"]["machine"][
                "carried_forward_committed_hours"
            ]
        ) > 0
        assert Decimal(
            capacity_report["capacity_utilisation"]["labour"][
                "carried_forward_committed_hours"
            ]
        ) > 0
        released_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.reference == released_reference,
        ))
        source_operation = session.scalar(select(ScheduleOperation).where(
            ScheduleOperation.schedule_batch_id == released_order.schedule_batch_id,
            ScheduleOperation.outsourced.is_(False),
        ).order_by(ScheduleOperation.sequence))
        segment = session.scalar(select(ScheduleOperationSegment).where(
            ScheduleOperationSegment.operation_id == source_operation.id,
        ).order_by(ScheduleOperationSegment.sequence))
        assert segment is not None
        original_machine_load = segment.machine_load_hours
        segment.machine_load_hours += Decimal("1")
        session.flush()
        with pytest.raises(ValueError, match="segments do not reconcile"):
            capacity_commitment_snapshot(
                session, "dated-revision-execution", REVISION_EFFECTIVE,
            )
        segment.machine_load_hours = original_machine_load
        session.flush()
        revised_periods = session.scalars(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == revision_schedule.id,
        )).all()
        assert any(period.committed_hours > 0 for period in revised_periods)
        assert all(
            period.committed_hours + period.allocated_hours
            <= period.practical_capacity_hours
            for period in revised_periods
        )
        assert Decimal(baseline_schedule["scheduled_good_output"]) >= Decimal(
            capacity_report["scheduled_good_output"]
        )
        snapshots = session.scalars(select(MRPCommitmentSnapshot)).all()
        assert len(snapshots) == 1
        assert snapshots[0].execution_run_id == run.id
        session.commit()

    database_url = mrp_ready.url.render_as_string(hide_password=False)
    assert main([
        "--database-url", database_url, "create-production-plan-revision",
        "--run", "dated-revision-execution",
        "--mrp-run", "dated-revision-execution-mrp-2",
        "--schedule-run", "dated-revision-execution-schedule-2",
        "--effective-date", REVISION_EFFECTIVE.isoformat(),
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["revision_number"] == 2
    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "dated-revision-execution",
        ))
        result["revision_id"] = session.scalar(select(ExecutionPlanRevision.id).where(
            ExecutionPlanRevision.execution_run_id == run.id,
            ExecutionPlanRevision.revision_number == 2,
        ))
        assert result["revision_number"] == 2
        assert result["superseded_unreleased_orders"] > 0
        assert result["additional_releases_authorized"] is False
        assert result["capacity_continuity"] == "hourly_machine_and_labour_loads_enforced"
        assert result["machine_identity_granularity"] == "work_centre_only"
        session.commit()
        generated = generate_production_orders(session, "dated-revision-execution")
        assert generated["revision_number"] == 2
        assert generated["production_orders_created"] > 0
        assert generate_production_orders(
            session, "dated-revision-execution",
        )["idempotent_replay"]
        report_before = production_execution_report(
            session, "dated-revision-execution", AS_OF,
        )
        report_after = production_execution_report(
            session, "dated-revision-execution", REVISION_EFFECTIVE,
        )
        assert report_before["active_revision_number"] == 1
        assert report_before["plan_revisions"][0]["status_as_of"] == "active"
        assert report_after["active_revision_number"] == 2
        assert report_after["plan_revisions"][0]["status_as_of"] == "superseded"
        assert report_after["plan_revisions"][1]["status_as_of"] == "active"
        session.commit()
        assert main([
            "--database-url", database_url, "production-plan-revision-report",
            "--run", "dated-revision-execution",
            "--as-of", REVISION_EFFECTIVE.isoformat(),
        ]) == 0
        cli_report = json.loads(capsys.readouterr().out)
        assert cli_report["active_revision_number"] == 2
        session.rollback()
        new_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run_id,
            ProductionOrder.plan_revision_id == result["revision_id"],
        ).order_by(ProductionOrder.reference))
        assert new_order is not None
        new_reference = new_order.reference
        session.commit()
        release_result = release_production_orders(
            session, "dated-revision-execution", REVISION_EFFECTIVE,
            order_references=[new_reference],
        )
        assert release_result["orders_released"] == 0
        assert release_result["blocked_counts"] == {"resource_blocked": 1}
        assert validate_production_execution(
            session, "dated-revision-execution", REVISION_EFFECTIVE,
        )["valid"]
        session.commit()

    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "dated-revision-execution",
        ))
        released_order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == released_reference,
        ))
        history_after = [
            (row.id, row.event_date, row.sequence, row.status, row.reason_code,
             row.source, row.detail_json, row.idempotency_key)
            for row in session.scalars(select(ProductionOrderEvent).where(
                ProductionOrderEvent.production_order_id == released_order.id,
            ).order_by(ProductionOrderEvent.sequence)).all()
        ]
        assert history_after[:len(history_before)] == history_before
        assert [
            (row.id, row.order_id, row.order_line_id, row.allocated_good_quantity)
            for row in session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == released_order.id,
            ).order_by(ProductionOrderPegging.order_line_id)).all()
        ] == pegging_before
        assert [
            (row.id, row.requirement_id, row.inventory_reservation_id, row.reserved_quantity,
             row.reservation_date, row.reservation_key)
            for row in session.scalars(select(ProductionMaterialReservation).where(
                ProductionMaterialReservation.production_order_id == released_order.id,
            ).order_by(ProductionMaterialReservation.id)).all()
        ] == reservations_before
        connection = session.connection()
        assert connection.execute(
            text("SELECT * FROM journal_entries ORDER BY id"),
        ).all() == journal_entries_before
        assert connection.execute(
            text("SELECT * FROM journal_lines ORDER BY id"),
        ).all() == journal_lines_before
        opening_run_id = session.scalar(select(InventoryRun.id).where(
            InventoryRun.run_key == OPENING_RUN_KEY,
        ))
        assert connection.execute(
            text("SELECT * FROM inventory_movements WHERE run_id = :run_id ORDER BY id"),
            {"run_id": opening_run_id},
        ).all() == opening_movements_before
        assert inventory_snapshot(
            session, OPENING_RUN_KEY, date(2021, 1, 1),
        ) == opening_snapshot_before
    migration_path = tmp_path / "revision-downgrade-guard.db"
    sqlite_database_copy(Path(mrp_ready.url.database), migration_path)
    migration_engine = make_engine(
        f"sqlite:///{migration_path.as_posix()}",
    )
    try:
        with migration_engine.connect() as connection:
            with pytest.raises(
                RuntimeError,
                match="cannot downgrade while revision-aware capacity schedules",
            ):
                _migration(connection, "downgrade", "d82c19f7a350")
            connection.rollback()
    finally:
        migration_engine.dispose()
        sqlite_database_cleanup(migration_path)

    with Session(mrp_ready) as session:
        later_snapshot = capacity_commitment_snapshot(
            session, "dated-revision-execution", REVISION_HORIZON,
        )
        future_dates = sorted({
            date.fromisoformat(row["start_at"][:10])
            for row in later_snapshot["commitments"]
            if row["production_order_reference"] == released_reference
            and date.fromisoformat(row["start_at"][:10]) > REVISION_EFFECTIVE
        })
        assert future_dates
        earliest_completion = min(
            date.fromisoformat(row["end_at"][:10])
            for row in later_snapshot["commitments"]
            if row["production_order_reference"] == released_reference
        )
        elapsed_as_of = earliest_completion + timedelta(days=1)
        assert elapsed_as_of <= REVISION_HORIZON
        elapsed_snapshot = capacity_commitment_snapshot(
            session, "dated-revision-execution", elapsed_as_of,
        )
        assert any(
            row["production_order_reference"] == released_reference
            and row["unresolved_elapsed_commitment"]
            for row in elapsed_snapshot["unresolved_elapsed_commitments"]
        )
        next_effective = future_dates[0]

    with Session(mrp_ready) as session:
        _plan_revision_source(
            session, "dated-revision-execution", next_effective, revision_number=3,
        )
        session.commit()

    with Session(mrp_ready) as session:
        before_cancellation = capacity_commitment_snapshot(
            session, "dated-revision-execution", next_effective,
        )
    before_order_segments = {
        (
            row["production_order_operation_id"], row["segment_sequence"],
            row["start_at"], row["machine_load_hours"], row["labour_load_hours"],
        )
        for row in before_cancellation["commitments"]
        if row["production_order_reference"] == released_reference
        and date.fromisoformat(row["start_at"][:10]) >= next_effective
    }
    assert before_order_segments
    with Session(mrp_ready) as session:
        cancellation = cancel_released_production_order(
            session, "dated-revision-execution", released_reference,
            next_effective, "release future scheduled capacity",
        )
        assert cancellation["status"] == "cancelled"
        session.commit()

    with Session(mrp_ready) as session:
        after_cancellation = capacity_commitment_snapshot(
            session, "dated-revision-execution", next_effective,
        )
        after_order_segments = {
            (
                row["production_order_operation_id"], row["segment_sequence"],
                row["start_at"], row["machine_load_hours"], row["labour_load_hours"],
            )
            for row in after_cancellation["commitments"]
            if row["production_order_reference"] == released_reference
            and date.fromisoformat(row["start_at"][:10]) >= next_effective
        }
        assert before_order_segments.isdisjoint(after_order_segments)
        mrp_snapshot = session.scalar(select(MRPCommitmentSnapshot).join(
            MRPRun, MRPRun.id == MRPCommitmentSnapshot.mrp_run_id,
        ).where(MRPRun.name == "dated-revision-execution-mrp-3"))
        assert mrp_snapshot is not None
        mrp_snapshot.snapshot_json = json.dumps(
            production_commitments(
                session, "dated-revision-execution", next_effective,
            ),
            sort_keys=True, separators=(",", ":"),
        )
        session.commit()
        with pytest.raises(ValueError, match="capacity snapshot is stale"):
            create_execution_plan_revision(
                session, "dated-revision-execution",
                "dated-revision-execution-mrp-3",
                "dated-revision-execution-schedule-3",
                next_effective,
            )

    with Session(mrp_ready) as session:
        schedule_production(
            session, "dated-revision-execution-schedule-3-after-cancellation",
            "dated-revision-execution-mrp-3", next_effective, REVISION_HORIZON,
            execution_run_name="dated-revision-execution",
        )
        session.commit()
        result = create_execution_plan_revision(
            session, "dated-revision-execution",
            "dated-revision-execution-mrp-3",
            "dated-revision-execution-schedule-3-after-cancellation",
            next_effective,
        )
        assert result["revision_number"] == 3
        assert result["additional_releases_authorized"] is False
        generation = generate_production_orders(
            session, "dated-revision-execution",
        )
        assert generation["revision_number"] == 3
        assert generation["production_orders_created"] > 0
        execution_validation = validate_production_execution(
            session, "dated-revision-execution", next_effective,
        )
        assert execution_validation["valid"], execution_validation["violations"]
        historical = production_execution_report(
            session, "dated-revision-execution", REVISION_EFFECTIVE,
        )
        assert historical["active_revision_number"] == 2
        session.commit()


def test_revision_activation_serializes_with_released_order_cancellation(mrp_ready):
    with Session(mrp_ready) as session:
        _create_execution_with_horizon(session, "revision-cancel-race")
    reference = _fund_and_release_order(mrp_ready, "revision-cancel-race")
    with Session(mrp_ready) as session:
        _plan_revision_source(session, "revision-cancel-race", REVISION_EFFECTIVE)
        session.commit()

    barrier = Barrier(2)

    def activate_revision():
        barrier.wait()
        with Session(mrp_ready) as session:
            try:
                return create_execution_plan_revision(
                    session, "revision-cancel-race", "revision-cancel-race-mrp-2",
                    "revision-cancel-race-schedule-2", REVISION_EFFECTIVE,
                )
            except ValueError as exc:
                return {"error": str(exc)}

    def cancel_order():
        barrier.wait()
        with Session(mrp_ready) as session:
            try:
                return cancel_released_production_order(
                    session, "revision-cancel-race", reference, REVISION_EFFECTIVE,
                    "concurrent revision test",
                )
            except ValueError as exc:
                return {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        revision_future = pool.submit(activate_revision)
        cancellation_future = pool.submit(cancel_order)
        revision_result = revision_future.result()
        cancellation_result = cancellation_future.result()

    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "revision-cancel-race",
        ))
        revisions = session.scalars(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
        ).order_by(ExecutionPlanRevision.revision_number)).all()
        events = session.scalars(select(ExecutionPlanRevisionEvent).where(
            ExecutionPlanRevisionEvent.execution_run_id == run.id,
        ).order_by(ExecutionPlanRevisionEvent.sequence)).all()
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.reference == reference,
        ))
        assert len(events) == 1 + 2 * (len(revisions) - 1)
        if len(revisions) == 2:
            assert "error" not in revision_result
            assert "error" in cancellation_result
            assert len(revisions) == 2
            assert events[-2].status == "superseded"
            assert events[-1].status == "active"
            assert order.status == "released"
        else:
            assert "error" in revision_result
            assert "stale" in revision_result["error"]
            assert "error" not in cancellation_result
            assert order.status == "cancelled"
