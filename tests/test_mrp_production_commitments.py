from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.order_models import SalesOrder, SalesOrderCancellation, SalesOrderLine
from enterprisesim.cli import main
from enterprisesim.config import load_config
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.execution.models import (
    ExecutionPlanRevision, ManufacturingExecutionRun, ProductionMaterialRequirement, ProductionMaterialReservation,
    ProductionOrder, ProductionOrderEvent, ProductionOrderPegging,
)
from enterprisesim.execution.service import (
    _order_sort_key, cancel_released_production_order, create_execution_run,
    generate_production_orders, release_production_orders,
)
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.inventory.service import create_inventory_run, receive_inventory
from enterprisesim.mrp.models import MRPMaterialPlan, MRPOrderLine, MRPProductionPlan, MRPRun
from enterprisesim.mrp.reports import mrp_report
from enterprisesim.mrp.service import plan_mrp
from enterprisesim.scheduling.service import schedule_production
from test_mrp import AS_OF, _plan, mrp_ready, mrp_reference


def test_commitment_projection_on_small_dated_fixture():
    engine = create_engine("sqlite:///:memory:")
    tables = [
        SalesOrder.__table__, SalesOrderLine.__table__, SalesOrderCancellation.__table__,
        ManufacturingExecutionRun.__table__, ExecutionPlanRevision.__table__, ProductionOrder.__table__,
        ProductionOrderPegging.__table__, ProductionOrderEvent.__table__,
    ]
    for table in tables:
        table.create(engine)
    try:
        with Session(engine) as session:
            for run_id in (1, 2):
                session.add(ManufacturingExecutionRun(
                    id=run_id, name=f"branch-{run_id}", company_id=1, company_simulation_run_id=1,
                    scheduling_run_id=run_id, mrp_run_id=run_id, inventory_run_id=run_id,
                    sales_order_run_id=1, credit_run_id=1, manufacturing_revision_id=1,
                    as_of_date=AS_OF, horizon_date=AS_OF + timedelta(days=30),
                    release_policy="earliest_planned_start", release_window_days=14,
                    config_version="test", config_json="{}", config_hash="x",
                    input_hash="x", inventory_baseline_hash="x",
                ))
            session.add(SalesOrder(
                id=1, run_id=1, quotation_id=1, quotation_run_id=1, company_run_id=1,
                customer_id=1, reference="S1", created_date=AS_OF, currency_code="GBP",
                transaction_total=Decimal("47"), frozen_gbp_total=Decimal("47"),
                original_fx_rate=Decimal("1"), fx_observation_date=AS_OF, payment_days=30,
                commercial_priority="normal", commercial_status="open", credit_status="released",
                fulfilment_status="unfulfilled", initial_credit_status="pending_approval",
            ))
            session.add(SalesOrderLine(
                id=1, order_id=1, quotation_id=1, proposal_id=1, request_id=1, product_id=1,
                sku="P1", unit="each", ordered_quantity=47,
                transaction_unit_price=Decimal("1"), transaction_total=Decimal("47"),
                frozen_gbp_unit_price=Decimal("1"), frozen_gbp_total=Decimal("47"),
                requested_delivery_date=AS_OF, indicative_planned_delivery_date=AS_OF,
                customer_region="UK", product_type="manufactured",
            ))
            session.add(ExecutionPlanRevision(
                id=1, execution_run_id=1, revision_number=1, mrp_run_id=1, scheduling_run_id=1,
                effective_date=AS_OF, input_hash="x", creation_source="test",
            ))
            for order_id in (1, 2):
                session.add(ProductionOrder(
                    id=order_id, execution_run_id=1, schedule_batch_id=order_id,
                    plan_revision_id=1,
                    reference=f"P{order_id}", product_id=1, facility_id=1, manufacturing_revision_id=1,
                    planned_start_quantity=Decimal("9"), expected_good_output=Decimal("9"),
                    required_good_output=Decimal("9"), planned_start_at=datetime.combine(AS_OF, datetime.min.time()),
                    planned_completion_at=datetime.combine(AS_OF, datetime.min.time()),
                    requested_delivery_date=AS_OF, commercial_priority="normal",
                    source_order_references_json="[]", frozen_bom_json="{}", frozen_routing_json="[]",
                    frozen_input_hash="x", created_date=AS_OF, status="released",
                ))
                session.add(ProductionOrderPegging(
                    production_order_id=order_id, order_id=1, order_line_id=1,
                    allocated_good_quantity=Decimal("9"), requested_delivery_date=AS_OF,
                    commercial_priority="normal",
                ))
                session.add(ProductionOrderEvent(
                    execution_run_id=1, production_order_id=order_id,
                    event_date=AS_OF + timedelta(days=order_id), sequence=1, status="released",
                    reason_code="test", source="test", detail_json="{}", idempotency_key=f"release-{order_id}",
                ))
            session.add(ProductionOrderEvent(
                execution_run_id=1, production_order_id=1, event_date=AS_OF + timedelta(days=3),
                sequence=2, status="cancelled", reason_code="test", source="test",
                detail_json="{}", idempotency_key="cancel-1",
            ))
            session.add(SalesOrderCancellation(
                order_line_id=1, event_date=AS_OF + timedelta(days=2), quantity=37, reason="test",
            ))
            session.flush()
            assert production_commitments(session, "branch-1", AS_OF)["lines"] == []
            first = production_commitments(session, "branch-1", AS_OF + timedelta(days=1))["lines"][0]
            assert Decimal(first["released_quantity"]) == 9
            second = production_commitments(session, "branch-1", AS_OF + timedelta(days=2))["lines"][0]
            assert Decimal(second["released_quantity"]) == 18
            assert Decimal(second["eligible_quantity"]) == 10
            assert Decimal(second["excess_quantity"]) == 8
            third = production_commitments(session, "branch-1", AS_OF + timedelta(days=3))["lines"][0]
            assert Decimal(third["released_quantity"]) == 9
            assert Decimal(third["excess_quantity"]) == 0
            assert production_commitments(session, "branch-2", AS_OF + timedelta(days=3))["lines"] == []
            session.add(SalesOrderCancellation(
                order_line_id=1, event_date=AS_OF + timedelta(days=4), quantity=10, reason="test",
            ))
            session.flush()
            fully_cancelled = production_commitments(session, "branch-1", AS_OF + timedelta(days=4))["lines"][0]
            assert Decimal(fully_cancelled["outstanding_quantity"]) == 0
            assert Decimal(fully_cancelled["excess_quantity"]) == 9
    finally:
        engine.dispose()


def _plan_branch(session, name, when, horizon, branch=None, inventory="mrp-release-stock"):
    return plan_mrp(
        session, name, "mrp-orders", "mrp-credit", inventory, when, horizon,
        execution_run_name=branch,
    )


def _line(session, name, line_id):
    return session.scalar(select(MRPOrderLine).join(MRPRun).where(
        MRPRun.name == name, MRPOrderLine.order_line_id == line_id,
    ))


def test_dated_commitments_reduce_only_uncommitted_mrp_demand(mrp_ready, capsys):
    horizon = AS_OF + timedelta(days=30)
    with Session(mrp_ready) as session:
        plan_mrp(session, "commit-source", "mrp-orders", "mrp-credit", "mrp-release-stock", AS_OF, horizon)
        schedule_production(session, "commit-schedule", "commit-source", AS_OF, horizon)
        create_inventory_run(session, load_config().name, "commit-other-stock", AS_OF, end_date=horizon)
        create_execution_run(session, "commit-execution", "commit-schedule")
        create_execution_run(session, "commit-other", "commit-schedule", inventory_run_key="commit-other-stock")
        generate_production_orders(session, "commit-execution")
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "commit-execution"))
        orders = sorted(session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id)).all(), key=lambda row: _order_sort_key(run, row))
        single_link = []
        for order in orders:
            links = session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == order.id)).all()
            if len(links) == 1 and (order.planned_start_at.date() - AS_OF).days <= 14:
                single_link.append((order, links[0]))
        assert len(single_link) >= 2
        (first, first_link), (second, second_link) = single_link[:2]
        line = session.get(SalesOrderLine, first_link.order_line_id)
        line.ordered_quantity = 47
        first_link.allocated_good_quantity = Decimal("9")
        second_link.order_line_id = line.id
        second_link.order_id = line.order_id
        second_link.allocated_good_quantity = Decimal("9")
        references = [first.reference, second.reference]
        order_ids = [first.id, second.id]
        line_id = line.id
        product_id = line.product_id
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
        finished_facility_id = first.facility_id
        finished_item = session.scalar(select(InventoryItem).where(
            InventoryItem.product_id == product_id, InventoryItem.category == "finished_goods"))
        finished_location = session.scalar(select(InventoryLocation).join(InventoryWarehouse).where(
            InventoryWarehouse.facility_id == finished_facility_id, InventoryLocation.location_type == "finished_goods",
        ).order_by(InventoryLocation.code))
        assert finished_item is not None and finished_location is not None
        finished = (finished_item.item_code, finished_location.code)
        session.commit()
        empty = production_commitments(session, "commit-execution", AS_OF)
        assert empty["lines"] == []
        assert production_commitments(session, "commit-other", AS_OF)["lines"] == []
        session.commit()
        _plan_branch(session, "commit-empty", AS_OF, horizon, "commit-execution")
        session.commit()
        _plan_branch(session, "commit-default", AS_OF, horizon)
        assert _line(session, "commit-empty", line_id).net_production_quantity == \
            _line(session, "commit-default", line_id).net_production_quantity == Decimal("47")

    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipts):
        with Session(mrp_ready) as session:
            receive_inventory(session, "mrp-release-stock", item_code, facility_id, location_code,
                              quantity, Decimal("1"), AS_OF, f"commit-stock-{index}", "test")
    with Session(mrp_ready) as session:
        released = release_production_orders(session, "commit-execution", AS_OF, order_references=references)
        assert released["orders_released"] == 2, released
    with Session(mrp_ready) as session:
        receive_inventory(session, "mrp-release-stock", finished[0], finished_facility_id, finished[1],
                          Decimal("5"), Decimal("1"), AS_OF, "commit-finished", "test")
    with Session(mrp_ready) as session:
        before = inventory_snapshot(session, "mrp-release-stock", AS_OF)
        reservations_before = session.execute(select(
            ProductionMaterialReservation.id, ProductionMaterialReservation.reserved_quantity,
        ).where(ProductionMaterialReservation.production_order_id.in_(order_ids)).order_by(
            ProductionMaterialReservation.id)).all()
        statuses_before = session.execute(select(ProductionOrder.id, ProductionOrder.status).where(
            ProductionOrder.id.in_(order_ids)).order_by(ProductionOrder.id)).all()
        snapshot = production_commitments(session, "commit-execution", AS_OF)
        fact = next(row for row in snapshot["lines"] if row["order_line_id"] == line_id)
        assert Decimal(fact["released_quantity"]) == 18
        session.commit()
        summary = _plan_branch(session, "commit-partial", AS_OF, horizon, "commit-execution")
        assert Decimal(next(row for row in summary["production_commitments"]["lines"]
                            if row["order_line_id"] == line_id)["eligible_quantity"]) == 18
        assert _line(session, "commit-partial", line_id).finished_goods_quantity == 5
        assert _line(session, "commit-partial", line_id).net_production_quantity == 24
        target_plans = session.scalars(select(MRPProductionPlan).join(MRPRun).where(
            MRPRun.name == "commit-partial", MRPProductionPlan.product_id == product_id,
            MRPProductionPlan.facility_id == finished_facility_id,
        )).all()
        assert sum((plan.required_finished_quantity for plan in target_plans), Decimal(0)) >= 24
        assert mrp_report(session, "commit-partial")["production_commitments"] == summary["production_commitments"]
        material_plan, item = session.execute(select(MRPMaterialPlan, InventoryItem).join(
            InventoryItem, InventoryItem.id == MRPMaterialPlan.inventory_item_id
        ).join(MRPRun, MRPRun.id == MRPMaterialPlan.mrp_run_id).where(
            MRPRun.name == "commit-partial"
        ).order_by(MRPMaterialPlan.need_week, MRPMaterialPlan.id)).first()
        available = sum((location["available_quantity"] for location in before["locations"]
                         if location["item_code"] == item.item_code
                         and location["facility_id"] == material_plan.facility_id), Decimal(0))
        assert material_plan.available_before == available
        assert material_plan.gross_requirement > 0
        assert reservations_before
        assert inventory_snapshot(session, "mrp-release-stock", AS_OF) == before
        assert session.execute(select(
            ProductionMaterialReservation.id, ProductionMaterialReservation.reserved_quantity,
        ).where(ProductionMaterialReservation.production_order_id.in_(order_ids)).order_by(
            ProductionMaterialReservation.id)).all() == reservations_before
        assert session.execute(select(ProductionOrder.id, ProductionOrder.status).where(
            ProductionOrder.id.in_(order_ids)).order_by(ProductionOrder.id)).all() == statuses_before
        session.commit()
        assert _plan_branch(session, "commit-partial", AS_OF, horizon, "commit-execution")["idempotent_replay"]
        with pytest.raises(ValueError, match="lineage"):
            _plan_branch(session, "bad-branch", AS_OF, horizon, "commit-other")
        session.add(SalesOrderCancellation(order_line_id=line_id, event_date=AS_OF + timedelta(days=1),
                                           quantity=29, reason="test full commitment"))
        session.commit()
        _plan_branch(session, "commit-full", AS_OF + timedelta(days=1), horizon, "commit-execution")
        assert _line(session, "commit-full", line_id).net_production_quantity == 0
        assert _line(session, "commit-full", line_id).finished_goods_quantity == 0
        session.add(SalesOrderCancellation(order_line_id=line_id, event_date=AS_OF + timedelta(days=2),
                                           quantity=6, reason="test excess commitment"))
        session.commit()
        excess = _plan_branch(session, "commit-excess", AS_OF + timedelta(days=2), horizon, "commit-execution")
        fact = next(row for row in excess["production_commitments"]["lines"] if row["order_line_id"] == line_id)
        assert Decimal(fact["excess_quantity"]) == 6
        assert _line(session, "commit-excess", line_id).net_production_quantity == 0
        session.commit()
        cancel_released_production_order(session, "commit-execution", references[0],
                                         AS_OF + timedelta(days=3), "test")
        historical = production_commitments(session, "commit-execution", AS_OF)
        current = production_commitments(session, "commit-execution", AS_OF + timedelta(days=3))
        assert Decimal(next(row for row in historical["lines"] if row["order_line_id"] == line_id)["released_quantity"]) == 18
        assert Decimal(next(row for row in current["lines"] if row["order_line_id"] == line_id)["released_quantity"]) == 9
        assert production_commitments(session, "commit-other", AS_OF + timedelta(days=3))["lines"] == []
        session.commit()
        _plan_branch(session, "commit-cancelled", AS_OF + timedelta(days=3), horizon, "commit-execution")
        assert _line(session, "commit-cancelled", line_id).net_production_quantity == 0
        assert _line(session, "commit-cancelled", line_id).finished_goods_quantity == 3
        session.commit()
        cancel_released_production_order(session, "commit-execution", references[1],
                                         AS_OF + timedelta(days=4), "test")
        _plan_branch(session, "commit-both-cancelled", AS_OF + timedelta(days=4), horizon, "commit-execution")
        assert _line(session, "commit-both-cancelled", line_id).finished_goods_quantity == 5
        assert _line(session, "commit-both-cancelled", line_id).net_production_quantity == 7
        session.add(SalesOrderCancellation(order_line_id=line_id, event_date=AS_OF + timedelta(days=5),
                                           quantity=12, reason="test full customer cancellation"))
        session.commit()
        _plan_branch(session, "commit-customer-cancelled", AS_OF + timedelta(days=5), horizon, "commit-execution")
        assert _line(session, "commit-customer-cancelled", line_id) is None
        session.commit()
        assert _plan_branch(session, "commit-partial", AS_OF, horizon, "commit-execution")["idempotent_replay"]
    assert main([
        "--database-url", str(mrp_ready.url), "plan-mrp", "--run", "commit-cli",
        "--order-run", "mrp-orders", "--credit-run", "mrp-credit",
        "--inventory-run", "mrp-release-stock", "--execution-run", "commit-execution",
        "--as-of", AS_OF.isoformat(), "--horizon", horizon.isoformat(),
    ]) == 0
    assert '"execution_run": "commit-execution"' in capsys.readouterr().out
