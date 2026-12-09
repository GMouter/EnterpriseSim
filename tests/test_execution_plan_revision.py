from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from enterprisesim.execution.models import (
    ExecutionPlanRevision, ManufacturingExecutionRun, ProductionMaterialRequirement,
    ProductionMaterialReservation, ProductionOrder,
)
from enterprisesim.execution.service import (
    create_execution_run, generate_production_orders, release_production_orders,
    validate_production_execution,
)
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.service import receive_inventory
from enterprisesim.scheduling.service import schedule_production
from test_mrp import AS_OF, HORIZON, _plan, mrp_ready, mrp_reference


def _migration(connection, direction, revision):
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    getattr(command, direction)(config, revision)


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
