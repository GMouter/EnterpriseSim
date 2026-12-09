from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.order_models import SalesOrderCancellation, SalesOrderLine
from enterprisesim.execution.models import (
    ManufacturingExecutionRun, ProductionMaterialRequirement, ProductionMaterialReservation,
    ProductionOrder, ProductionOrderPegging,
)
from enterprisesim.execution.service import (
    _order_sort_key, _reconstruct_material_quantity, create_execution_run, generate_production_orders, release_production_orders,
    production_execution_report,
)
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.inventory.service import receive_inventory
from enterprisesim.scheduling.service import schedule_production
from test_mrp import AS_OF, HORIZON, _plan, mrp_ready, mrp_reference


def test_independent_hand_calculated_material_quantities():
    assert _reconstruct_material_quantity(Decimal("10"), Decimal("2.5"), Decimal("0.2"), 0) == (
        Decimal("25"), Decimal("32"))
    assert _reconstruct_material_quantity(Decimal("3"), Decimal("0.125"), Decimal("0.1"), 3) == (
        Decimal("0.375"), Decimal("0.417"))


def test_competing_orders_share_stock(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "checkpoint-competition-source", "mrp-release-stock")
        schedule_production(session, "checkpoint-competition-schedule", "checkpoint-competition-source", AS_OF, HORIZON)
        session.commit()
        create_execution_run(session, "checkpoint-competition", "checkpoint-competition-schedule")
        generate_production_orders(session, "checkpoint-competition")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "checkpoint-competition"))
        orders = sorted(session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id)).all(), key=lambda order: _order_sort_key(run, order))
        requirements = {}
        for order in orders:
            values = defaultdict(Decimal)
            for requirement in session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type.in_(["raw_material", "purchased_component"]),
            )):
                values[(requirement.inventory_item_id, requirement.facility_id)] += requirement.required_quantity
            requirements[order.id] = values
        pair = next(((first, second, set(requirements[first.id]) & set(requirements[second.id]))
                     for index, first in enumerate(orders) for second in orders[index + 1:]
                     if set(requirements[first.id]) & set(requirements[second.id])), None)
        assert pair is not None
        first, second, shared = pair
        constrained = sorted(shared)[0]
        totals = defaultdict(Decimal)
        for order in (first, second):
            for key, quantity in requirements[order.id].items():
                totals[key] += quantity
        totals[constrained] = requirements[first.id][constrained]
        receipts = []
        for (item_id, facility_id), quantity in totals.items():
            item = session.get(InventoryItem, item_id)
            location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
                InventoryWarehouse.facility_id == facility_id,
                InventoryLocation.location_type.in_(["material_storage", "component_storage", "production_staging"]),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert item is not None and location is not None
            receipts.append((item.item_code, facility_id, location.code, quantity))
        references = [first.reference, second.reference]
        session.commit()
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(mrp_ready) as session:
            receive_inventory(session, "mrp-release-stock", item_code, facility_id, location_code, quantity,
                              Decimal("1"), AS_OF, f"checkpoint-compete-{index}", "isolated competition")
    with Session(mrp_ready) as session:
        before = inventory_snapshot(session, "mrp-release-stock", AS_OF)
    barrier = Barrier(2)

    def release(reference):
        with Session(mrp_ready) as session:
            barrier.wait(timeout=30)
            return release_production_orders(session, "checkpoint-competition", AS_OF, order_references=[reference])

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(release, references))
    with Session(mrp_ready) as session:
        after = inventory_snapshot(session, "mrp-release-stock", AS_OF)
        assert sum(result["orders_released"] for result in results) == 1
        assert sum(result["blocked_counts"].get("material_blocked", 0) for result in results) == 1
        assert before["pools"] == after["pools"]
        assert all(row["available_quantity"] >= 0 for row in after["locations"])
        session.commit()
        retry = release_production_orders(session, "checkpoint-competition", AS_OF, order_references=references)
        assert retry["orders_released"] == 0


def test_aggregate_cancellation_limits_release_and_reports_later_excess(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "aggregate-source", "mrp-release-stock")
        schedule_production(session, "aggregate-schedule", "aggregate-source", AS_OF, HORIZON)
        session.commit()
        create_execution_run(session, "aggregate-execution", "aggregate-schedule")
        generate_production_orders(session, "aggregate-execution")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "aggregate-execution"))
        orders = sorted(session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id)).all(), key=lambda order: _order_sort_key(run, order))
        first, second = orders[:2]
        links = [session.scalar(select(ProductionOrderPegging).where(
            ProductionOrderPegging.production_order_id == order.id)) for order in (first, second)]
        assert all(link is not None for link in links)
        line = session.get(SalesOrderLine, links[0].order_line_id)
        line.ordered_quantity = 47
        links[0].allocated_good_quantity = Decimal("9")
        links[1].order_line_id = line.id
        links[1].order_id = line.order_id
        links[1].allocated_good_quantity = Decimal("9")
        session.add(SalesOrderCancellation(order_line_id=line.id, event_date=AS_OF, quantity=37, reason="test"))
        totals = defaultdict(Decimal)
        for order in (first, second):
            for requirement in session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type.in_(["raw_material", "purchased_component"]),
            )):
                totals[(requirement.inventory_item_id, requirement.facility_id)] += requirement.required_quantity
        receipts = []
        for (item_id, facility_id), quantity in totals.items():
            item = session.get(InventoryItem, item_id)
            location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
                InventoryWarehouse.facility_id == facility_id,
                InventoryLocation.location_type.in_(["material_storage", "component_storage", "production_staging"]),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            receipts.append((item.item_code, facility_id, location.code, quantity))
        refs = [first.reference, second.reference]
        line_id = line.id
        session.commit()
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(mrp_ready) as session:
            receive_inventory(session, "mrp-release-stock", item_code, facility_id, location_code, quantity,
                              Decimal("1"), AS_OF, f"aggregate-{index}", "aggregate test")
    with Session(mrp_ready) as session:
        result = release_production_orders(session, "aggregate-execution", AS_OF, order_references=refs)
        assert result["orders_released"] == 1
        assert result["blocked_counts"]["commercially_blocked"] == 1
        session.add(SalesOrderCancellation(order_line_id=line_id, event_date=AS_OF, quantity=2, reason="later"))
        session.commit()
        report = production_execution_report(session, "aggregate-execution", AS_OF)
        assert report["status_counts"]["released"] == 1
        assert report["excess_commitments_for_review"][0]["excess_quantity"] == "1.000000"


def test_concurrent_releases_cannot_double_commit_commercial_demand(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "concurrent-demand-source", "mrp-release-stock")
        schedule_production(
            session, "concurrent-demand-schedule", "concurrent-demand-source", AS_OF, HORIZON,
        )
        session.commit()
        create_execution_run(session, "concurrent-demand", "concurrent-demand-schedule")
        generate_production_orders(session, "concurrent-demand")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "concurrent-demand"))
        orders = sorted(session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id)).all(), key=lambda order: _order_sort_key(run, order))
        first, second = orders[:2]
        links = [session.scalar(select(ProductionOrderPegging).where(
            ProductionOrderPegging.production_order_id == order.id)) for order in (first, second)]
        assert all(link is not None for link in links)
        line = session.get(SalesOrderLine, links[0].order_line_id)
        line.ordered_quantity = 47
        links[0].allocated_good_quantity = Decimal("9")
        links[1].order_line_id = line.id
        links[1].order_id = line.order_id
        links[1].allocated_good_quantity = Decimal("9")
        session.add(SalesOrderCancellation(
            order_line_id=line.id, event_date=AS_OF, quantity=37, reason="concurrent demand test"))
        totals = defaultdict(Decimal)
        for order in (first, second):
            for requirement in session.scalars(select(ProductionMaterialRequirement).where(
                ProductionMaterialRequirement.production_order_id == order.id,
                ProductionMaterialRequirement.requirement_type.in_(["raw_material", "purchased_component"]),
            )):
                totals[(requirement.inventory_item_id, requirement.facility_id)] += requirement.required_quantity
        receipts = []
        for (item_id, facility_id), quantity in totals.items():
            item = session.get(InventoryItem, item_id)
            location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
                InventoryWarehouse.facility_id == facility_id,
                InventoryLocation.location_type.in_(["material_storage", "component_storage", "production_staging"]),
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert item is not None and location is not None
            receipts.append((item.item_code, facility_id, location.code, quantity))
        references = [first.reference, second.reference]
        ids = [first.id, second.id]
        session.commit()
    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(mrp_ready) as session:
            receive_inventory(
                session, "mrp-release-stock", item_code, facility_id, location_code,
                quantity, Decimal("1"), AS_OF, f"concurrent-demand-{index}", "commercial competition",
            )
    with Session(mrp_ready) as session:
        before = inventory_snapshot(session, "mrp-release-stock", AS_OF)
    barrier = Barrier(2)

    def release(reference):
        with Session(mrp_ready) as session:
            barrier.wait(timeout=30)
            return release_production_orders(session, "concurrent-demand", AS_OF, order_references=[reference])

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(release, references))
    assert sum(result["orders_released"] for result in results) == 1
    assert sum(result["blocked_counts"].get("commercially_blocked", 0) for result in results) == 1
    assert sum(result["blocked_counts"].get("material_blocked", 0) for result in results) == 0
    with Session(mrp_ready) as session:
        after = inventory_snapshot(session, "mrp-release-stock", AS_OF)
        assert before["pools"] == after["pools"]
        assert all(row["available_quantity"] >= 0 for row in after["locations"])
        statuses = dict(session.execute(select(ProductionOrder.id, ProductionOrder.status).where(
            ProductionOrder.id.in_(ids))).all())
        blocked_id = next(order_id for order_id, status in statuses.items() if status == "commercially_blocked")
        assert session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id == blocked_id)).all() == []
        reservation_count = len(session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id.in_(ids))).all())
        assert reservation_count > 0
        session.commit()
        retry = release_production_orders(session, "concurrent-demand", AS_OF, order_references=references)
        assert retry["orders_released"] == 0
        assert len(session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id.in_(ids))).all()) == reservation_count
