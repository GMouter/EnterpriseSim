import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from enterprisesim.cli import main
from enterprisesim.commercial.credit import assess_credit, generate_demonstration_snapshot
from enterprisesim.commercial.credit_config import load_credit_config
from enterprisesim.commercial.credit_models import CreditDecision, CreditRun
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.event_models import CustomerStateProjection
from enterprisesim.commercial.orders import generate_orders
from enterprisesim.commercial.order_models import OrderRun, SalesOrder, SalesOrderLine
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import load_pricing_config
from enterprisesim.commercial.quotation import generate, simulate_conversion
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.execution.config import load_execution_config
from enterprisesim.execution.models import (
    ManufacturingExecutionRun,
    ProductionMaterialRequirement,
    ProductionMaterialReservation,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderPegging,
    ProductionReleaseAudit,
)
from enterprisesim.execution.service import (
    cancel_released_production_order,
    create_execution_run,
    generate_production_orders,
    production_execution_report,
    release_production_orders,
    run_production_release_demonstration,
    validate_production_execution,
)
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.reports import inventory_snapshot, reconcile_opening_inventory
from enterprisesim.inventory.service import (
    OPENING_RUN_KEY,
    create_inventory_run,
    receive_inventory,
    receive_inventory,
    seed_opening_inventory,
)
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.models import ProductProfile, WorkCentre
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.mrp.config import MRPConfig, load_mrp_config
from enterprisesim.mrp.models import (
    MRPOrderLine,
    MRPProductionPlan,
    MRPRelease,
    MRPRun,
    MRPMaterialPlan,
)
from enterprisesim.mrp.reports import mrp_report
from enterprisesim.mrp.service import plan_mrp, release_mrp_requisitions
from enterprisesim.procurement.config import load_procurement_config
from enterprisesim.procurement.models import PurchaseRequisition
from enterprisesim.procurement.service import (
    create_procurement_run,
    seed_supplier_commercial_profiles,
)
from enterprisesim.reports import opening_balance_sheet
from enterprisesim.scheduling.config import CapacityOverrides, load_scheduling_config
from enterprisesim.scheduling.models import (
    ScheduleBatch,
    ScheduleCapacityPeriod,
    ScheduleOperation,
    ScheduleOperationSegment,
    SchedulingRun,
)
from enterprisesim.scheduling.reports import compare_schedules, export_schedule
from enterprisesim.scheduling.service import (
    schedule_production,
    schedule_report,
    validate_schedule,
)

AS_OF = date(2026, 3, 31)
HORIZON = date(2026, 3, 31)


@pytest.fixture(scope="module")
def mrp_reference(
    tmp_path_factory, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("mrp") / "mrp.db"
    sqlite_database_copy(seeded_database_template, database_path)
    url = f"sqlite:///{database_path.as_posix()}"
    engine = make_engine(url)
    company = load_config()
    with Session(engine) as session:
        seed_manufacturing(session, company, load_manufacturing_config())
    with Session(engine) as session:
        activate(session, company.name)
    with Session(engine) as session:
        save_simulation(session, load_economic_config(), "baseline", "mrp-economics", 42)
    with Session(engine) as session:
        simulate_demand(
            session, company.name, "mrp-economics", "mrp-demand",
            date(2026, 1, 1), AS_OF, 42, load_demand_config(),
        )
    with Session(engine) as session:
        run_pricing(session, "mrp-demand", "mrp-pricing", load_pricing_config())
    with Session(engine) as session:
        generate(session, "mrp-pricing", "mrp-quotes", AS_OF, load_quotation_config())
        simulate_conversion(session, "mrp-quotes", 42)
    with Session(engine) as session:
        generate_orders(session, "mrp-quotes", "mrp-orders", AS_OF)
        seed_opening_receivables(session, company.name)
        generate_demonstration_snapshot(
            session, company.name, "mrp-exposure", date(2025, 12, 31), "normal",
        )
    with Session(engine) as session:
        assess_credit(
            session, "mrp-orders", "mrp-exposure", "mrp-credit", "balanced", AS_OF,
            load_credit_config(),
        )
    with Session(engine) as session:
        seed_opening_inventory(session, company.name)
        create_inventory_run(
            session, company.name, "mrp-empty-stock", date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )
        create_inventory_run(
            session, company.name, "mrp-release-stock", date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )
    engine.dispose()
    try:
        yield database_path
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def mrp_ready(mrp_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup):
    database_path = tmp_path / "mrp.db"
    sqlite_database_copy(mrp_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _plan(session, name="mrp-plan", inventory_run="mrp-empty-stock"):
    return plan_mrp(
        session, name, "mrp-orders", "mrp-credit", inventory_run, AS_OF, HORIZON,
    )


def test_mrp_configuration_cli_and_planning_reconciliation(mrp_ready, capsys):
    assert main(["validate-production-release-config"]) == 0
    assert load_execution_config().version in capsys.readouterr().out
    assert main(["validate-mrp-config"]) == 0
    assert load_mrp_config().version in capsys.readouterr().out
    assert main(["validate-scheduling-config"]) == 0
    assert "scheduling-synthetic-v1" in capsys.readouterr().out

    with Session(mrp_ready) as session:
        summary = _plan(session)
        assert summary["category_reconciled"] is True
        assert summary["eligible_order_lines"] > 0
        assert summary["production_plan_count"] > 0
        assert summary["material_plan_count"] > 0
        report = mrp_report(session, "mrp-plan")
        categories = report["credit_categories"]
        run_id = session.scalar(select(MRPRun.id).where(MRPRun.name == "mrp-plan"))
        rows = session.scalars(select(MRPOrderLine).where(
            MRPOrderLine.mrp_run_id == run_id
        )).all()
        assert sum(category["count"] for category in categories.values()) == len(rows)
        assert sum(
            (Decimal(category["value_gbp"]) for category in categories.values()),
            Decimal(0),
        ) == Decimal(summary["eligible_commitment_gbp"])
        assert report["approved_backlog_gbp"] == categories["approved"]["value_gbp"]
        supported_lines = session.execute(
            select(MRPOrderLine, SalesOrderLine)
            .join(SalesOrderLine, SalesOrderLine.id == MRPOrderLine.order_line_id)
            .where(
                MRPOrderLine.mrp_run_id == run_id,
                MRPOrderLine.credit_status == "approved",
                SalesOrderLine.estimated_standard_cost_gbp.is_not(None),
            )
        ).all()
        assert supported_lines
        for mrp_line, source_line in supported_lines:
            assert mrp_line.supported_standard_cost_gbp == (
                source_line.estimated_standard_cost_gbp * mrp_line.outstanding_quantity
            ).quantize(Decimal(".01"))
            assert mrp_line.incremental_planned_standard_cost_gbp == (
                source_line.estimated_standard_cost_gbp * mrp_line.net_production_quantity
            ).quantize(Decimal(".01"))
        assert Decimal(report["supported_standard_cost_on_ordered_products_gbp"]) > 0
        assert Decimal(report["incremental_planned_manufacturing_standard_cost_gbp"]) >= 0
        assert Decimal(report["existing_inventory_carrying_value_allocated_gbp"]) >= 0
        assert all(
            Decimal(item["gross_requirement"]) >= 0
            and Decimal(item["proposed_quantity"]) >= 0
            for item in report["material_plans"]
        )
        profiles = {
            row.product_id: row.batch_size for row in session.scalars(
                select(ProductProfile)
            )
        }
        production = session.scalars(select(MRPProductionPlan).where(
            MRPProductionPlan.mrp_run_id == run_id
        )).all()
        assert all(
            plan.planned_start_quantity % Decimal(profiles[plan.product_id]) == 0
            and plan.planned_output_quantity >= plan.required_finished_quantity
            and plan.batch_surplus_quantity
            == plan.planned_output_quantity - plan.required_finished_quantity
            for plan in production
        )


def test_mrp_as_of_replay_and_future_credit_decisions_are_excluded(mrp_ready):
    with Session(mrp_ready) as session:
        initial = _plan(session, "mrp-asof")
    with Session(mrp_ready) as session:
        replay = _plan(session, "mrp-asof")
        assert replay["idempotent_replay"] is True
        assert replay["input_hash"] == initial["input_hash"]

    with Session(mrp_ready) as session:
        source = session.scalar(select(CreditDecision).where(
            CreditDecision.decision_date <= AS_OF
        ).order_by(CreditDecision.id).limit(1))
        credit_run_id = source.run_id
        future = {
            column.name: getattr(source, column.name)
            for column in CreditDecision.__table__.columns
            if column.name != "id"
        }
        future["decision_date"] = date(2026, 4, 1)
        future["sequence"] += 1
        future["status"] = "held" if source.status != "held" else "approved"
        session.execute(insert(CreditDecision).values(**future))
        session.commit()

    with Session(mrp_ready) as session:
        after_future = _plan(session, "mrp-asof-future")
        assert after_future["input_hash"] == initial["input_hash"]
        assert after_future["credit_categories"] == initial["credit_categories"]
        assert credit_run_id is not None


def test_mrp_customer_lookup_is_per_call_and_observes_state_changes(mrp_ready, monkeypatch):
    import enterprisesim.mrp.service as service

    original = service.customer_state_at
    calls = []

    def tracked(session, run_id, customer_id, when):
        state = original(session, run_id, customer_id, when)
        calls.append((run_id, customer_id, when, state["credit_restricted"]))
        return state

    monkeypatch.setattr(service, "customer_state_at", tracked)
    with Session(mrp_ready) as session:
        order_run = session.scalar(select(OrderRun).where(OrderRun.name == "mrp-orders"))
        credit_run = session.scalar(select(CreditRun).where(CreditRun.name == "mrp-credit"))
        company_run = session.get(CompanySimulationRun, order_run.company_run_id)
        service._line_and_order_population(session, order_run, credit_run, AS_OF, HORIZON, company_run)
        first = list(calls)
        assert len(first) == len({row[:3] for row in first})
        projection = session.scalar(select(CustomerStateProjection).where(
            CustomerStateProjection.company_run_id == company_run.id,
            CustomerStateProjection.customer_id == first[0][1],
            CustomerStateProjection.effective_date <= AS_OF,
        ).order_by(CustomerStateProjection.effective_date.desc(), CustomerStateProjection.sequence.desc()))
        if projection is None:
            projection = CustomerStateProjection(
                company_run_id=company_run.id, customer_id=first[0][1],
                effective_date=AS_OF, sequence=0, activity_status="active",
                demand_multiplier=Decimal(1), relationship_delta=Decimal(0),
                price_sensitivity_multiplier=Decimal(1), credit_risk="high",
                credit_restricted=not first[0][3],
            )
            session.add(projection)
        else:
            projection.credit_restricted = not projection.credit_restricted
        session.flush()
        calls.clear()
        service._line_and_order_population(session, order_run, credit_run, AS_OF, HORIZON, company_run)
        assert len(calls) == len({row[:3] for row in calls})
        updated = next(row for row in calls if row[1] == projection.customer_id)
        assert updated[3] != first[0][3]


def test_mrp_inventory_netting_stays_in_its_run_branch(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "mrp-stock-baseline")
        baseline_run_id = session.scalar(select(MRPRun.id).where(
            MRPRun.name == "mrp-stock-baseline"
        ))
        target = session.scalar(select(MRPOrderLine).where(
            MRPOrderLine.mrp_run_id == baseline_run_id,
            MRPOrderLine.credit_status == "approved",
            MRPOrderLine.net_production_quantity > 0,
        ).order_by(
            MRPOrderLine.need_date, MRPOrderLine.order_id, MRPOrderLine.order_line_id,
        ).limit(1))
        assert target is not None
        product_id = target.product_id
        facility_id = target.facility_id
        baseline_finished_quantity = session.scalar(select(
            func.sum(MRPOrderLine.finished_goods_quantity)
        ).where(
            MRPOrderLine.mrp_run_id == baseline_run_id,
            MRPOrderLine.product_id == product_id,
            MRPOrderLine.facility_id == facility_id,
            MRPOrderLine.credit_status == "approved",
        ))
        baseline_net_production = session.scalar(select(
            func.sum(MRPOrderLine.net_production_quantity)
        ).where(
            MRPOrderLine.mrp_run_id == baseline_run_id,
            MRPOrderLine.product_id == product_id,
            MRPOrderLine.facility_id == facility_id,
            MRPOrderLine.credit_status == "approved",
        ))
        profile = session.scalar(select(ProductProfile).where(
            ProductProfile.product_id == product_id
        ))
        item = session.scalar(select(InventoryItem).where(
            InventoryItem.product_id == product_id,
            InventoryItem.category == "finished_goods",
        ))
        facility_id = facility_id or profile.facility_id
        item_code = item.item_code
        location_code = session.scalar(
            select(InventoryLocation.code)
            .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
            .where(
                InventoryWarehouse.facility_id == facility_id,
                InventoryLocation.location_type == "finished_goods",
            )
        )
        session.commit()

    with Session(mrp_ready) as session:
        receive_inventory(
            session, "mrp-empty-stock", item_code, facility_id, location_code,
            Decimal("1"), Decimal("100.00"), date(2026, 1, 1),
            "mrp-test-fg-receipt", "isolated MRP stock-netting test",
        )
    with Session(mrp_ready) as session:
        _plan(session, "mrp-stock-after-receipt")
        stock = inventory_snapshot(session, "mrp-empty-stock", AS_OF)
        assert any(
            row["item_code"] == item_code and row["available_quantity"] == Decimal("1.000000")
            for row in stock["locations"]
        )
        stock_run_id = session.scalar(select(MRPRun.id).where(
            MRPRun.name == "mrp-stock-after-receipt"
        ))
        finished_quantity = session.scalar(select(
            func.sum(MRPOrderLine.finished_goods_quantity)
        ).where(
            MRPOrderLine.mrp_run_id == stock_run_id,
            MRPOrderLine.product_id == product_id,
            MRPOrderLine.facility_id == facility_id,
            MRPOrderLine.credit_status == "approved",
        ))
        net_production = session.scalar(select(
            func.sum(MRPOrderLine.net_production_quantity)
        ).where(
            MRPOrderLine.mrp_run_id == stock_run_id,
            MRPOrderLine.product_id == product_id,
            MRPOrderLine.facility_id == facility_id,
            MRPOrderLine.credit_status == "approved",
        ))
        assert Decimal(finished_quantity) - Decimal(baseline_finished_quantity or 0) == Decimal(1)
        assert Decimal(baseline_net_production) - Decimal(net_production) == Decimal(1)
        session.commit()

        with pytest.raises(ValueError, match="2021 opening inventory"):
            plan_mrp(
                session, "mrp-opening-stock-rejected", "mrp-orders", "mrp-credit",
                OPENING_RUN_KEY, AS_OF, HORIZON,
            )


def test_mrp_requisition_release_is_atomic_and_idempotent(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "mrp-release-plan", "mrp-release-stock")
        seed_supplier_commercial_profiles(session, load_config().name)
        create_procurement_run(
            session, load_config().name, "mrp-procurement", "mrp-release-stock",
            "mrp-economics", "balanced", date(2026, 1, 1), date(2026, 6, 30),
            42, load_procurement_config(),
        )

    with Session(mrp_ready) as session:
        result = release_mrp_requisitions(
            session, "mrp-release-plan", "mrp-procurement", AS_OF,
        )
        assert result["created_requisitions"] > 0
        assert result["released_requisitions"] == result["created_requisitions"]
        count = session.scalar(select(func.count(PurchaseRequisition.id)))

    with Session(mrp_ready) as session:
        replay = release_mrp_requisitions(
            session, "mrp-release-plan", "mrp-procurement", AS_OF,
        )
        assert replay["created_requisitions"] == 0
        assert replay["idempotent_replay"] is True
        assert session.scalar(select(func.count(PurchaseRequisition.id))) == count
        release_run_id = session.scalar(select(MRPRun.id).where(
            MRPRun.name == "mrp-release-plan"
        ))
        releases = session.scalars(select(MRPRelease).where(
            MRPRelease.mrp_run_id == release_run_id
        )).all()
        assert len(releases) == count


def test_mrp_does_not_change_opening_balances_or_post_journals(mrp_ready):
    with Session(mrp_ready) as session:
        company = session.scalar(select(Company).where(
            Company.name == load_config().name
        ))
        opening_before = opening_balance_sheet(session, company.id)
        journal_count = session.scalar(select(func.count(JournalEntry.id)))
        inventory_before = reconcile_opening_inventory(session, company.name)
        receivables_before = reconcile_opening(session, company.name)
        assert inventory_before["reconciled"] is True
        assert inventory_before["total_gbp"] == "12000000.00"
        assert receivables_before["reconciled"] is True
        assert receivables_before["subledger_gbp"] == "12000000.00"
        session.commit()

    with Session(mrp_ready) as session:
        _plan(session, "mrp-preservation")

    with Session(mrp_ready) as session:
        company = session.scalar(select(Company).where(
            Company.name == load_config().name
        ))
        opening_after = opening_balance_sheet(session, company.id)
        assert [
            (row.code, row.debit, row.credit) for row in opening_after
        ] == [
            (row.code, row.debit, row.credit) for row in opening_before
        ]
        assert session.scalar(select(func.count(JournalEntry.id))) == journal_count
        assert reconcile_opening_inventory(session, company.name)["total_gbp"] == "12000000.00"
        assert reconcile_opening(session, company.name)["subledger_gbp"] == "12000000.00"


def test_mrp_config_rejects_nonpositive_order_increment():
    config = load_mrp_config().model_dump()
    config["default_order_increment"] = Decimal(0)
    with pytest.raises(ValueError):
        MRPConfig.model_validate(config)


def test_finite_capacity_schedule_is_replayable_and_policy_isolated(mrp_ready, tmp_path):
    with Session(mrp_ready) as session:
        mrp = _plan(session, "schedule-source")
        journal_count_before = session.scalar(select(func.count()).select_from(JournalEntry))
        opening_before = opening_balance_sheet(session, load_config().name)
        inventory_before = reconcile_opening_inventory(session, load_config().name)
        receivables_before = reconcile_opening(session, load_config().name)
        session.commit()
        first = schedule_production(
            session, "schedule-edd", "schedule-source", AS_OF, HORIZON,
            policy="earliest_due_date", config=load_scheduling_config(),
        )
        replay = schedule_production(
            session, "schedule-edd", "schedule-source", AS_OF, HORIZON,
            policy="earliest_due_date", config=load_scheduling_config(),
        )
        alternative = schedule_production(
            session, "schedule-priority", "schedule-source", AS_OF, HORIZON,
            policy="commercial_priority", config=load_scheduling_config(),
            overrides=CapacityOverrides(machine_availability_multiplier=Decimal(".95")),
        )
        assert first["batch_count"] > 0
        assert replay["input_hash"] == first["input_hash"]
        assert first["policy"] != alternative["policy"]
        assert first["run"] != alternative["run"]
        assert session.scalar(select(func.count()).select_from(SchedulingRun)) == 2
        for schedule_id in session.scalars(select(SchedulingRun.id)):
            validate_schedule(session, schedule_id)
        comparison = compare_schedules(session, ["schedule-edd", "schedule-priority"])
        assert len(comparison["runs"]) == 2
        report = schedule_report(session, "schedule-edd")
        assert report["production_by_sku"]
        assert all(
            "planned_start_quantity" in row
            for row in report["production_by_sku"]
        )
        assert report["capacity_by_work_centre_month"]
        assert all(
            "scheduled_setup_hours" in row
            and "scheduled_processing_hours" in row
            for row in report["capacity_by_work_centre_month"]
        )
        exports = export_schedule(session, "schedule-edd", tmp_path / "schedule")
        assert set(exports) == {
            "batches", "operations", "capacity", "capacity_rollup",
            "production_by_sku", "customer_orders",
        }
        assert all((tmp_path / f"schedule-{suffix}.csv").exists() for suffix in (
            "batches", "operations", "capacity", "capacity-rollup",
            "production-by-sku", "customer-orders",
        ))
        assert session.scalar(select(func.count()).select_from(JournalEntry)) == journal_count_before
        assert opening_balance_sheet(session, load_config().name) == opening_before
        assert reconcile_opening_inventory(session, load_config().name) == inventory_before
        assert reconcile_opening(session, load_config().name) == receivables_before
        assert mrp["category_reconciled"] is True


def test_scheduling_rejects_dates_outside_source_mrp_run(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "schedule-date-source")
        with pytest.raises(ValueError, match="schedule dates"):
            schedule_production(
                session, "schedule-invalid-date", "schedule-date-source",
                date(2026, 3, 30), HORIZON,
            )
        assert session.scalar(select(SchedulingRun.id).where(
            SchedulingRun.name == "schedule-invalid-date"
        )) is None


def test_independent_schedule_validator_detects_persisted_corruption(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "schedule-validator-source")
        session.commit()
        schedule_production(
            session, "schedule-validator-target", "schedule-validator-source",
            AS_OF, HORIZON, config=load_scheduling_config(),
        )
        run = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == "schedule-validator-target"
        ))
        assert run is not None
        assert validate_schedule(session, run.id)["valid"] is True

        machine_period = session.scalar(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == run.id,
            ScheduleCapacityPeriod.resource_type == "machine",
            ScheduleCapacityPeriod.allocated_hours > 0,
        ))
        labour_period = session.scalar(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == run.id,
            ScheduleCapacityPeriod.resource_type == "labour",
            ScheduleCapacityPeriod.allocated_hours > 0,
        ))
        assert machine_period is not None and labour_period is not None
        machine_practical = machine_period.practical_capacity_hours
        machine_period.practical_capacity_hours = machine_period.allocated_hours - Decimal(".01")
        machine_violations = {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        assert {"machine_overlap", "resource_capacity_exceeded"} <= machine_violations
        machine_period.practical_capacity_hours = machine_practical
        labour_practical = labour_period.practical_capacity_hours
        labour_period.practical_capacity_hours = labour_period.allocated_hours - Decimal(".01")
        labour_violations = {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        assert {"labour_overallocation", "resource_capacity_exceeded"} <= labour_violations
        labour_period.practical_capacity_hours = labour_practical

        operation = session.scalar(select(ScheduleOperation).where(
            ScheduleOperation.schedule_run_id == run.id,
            ScheduleOperation.sequence > 1,
            ScheduleOperation.schedule_status == "scheduled",
        ))
        assert operation is not None
        predecessor_id = operation.predecessor_operation_id
        operation.predecessor_operation_id = None
        assert "operation_precedence_reference_invalid" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        operation.predecessor_operation_id = predecessor_id
        end_at = operation.end_at
        operation.end_at = datetime.combine(HORIZON + timedelta(days=1), time.min) + timedelta(minutes=1)
        assert "operation_after_horizon" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        operation.end_at = end_at

        segment = session.scalar(select(ScheduleOperationSegment).join(
            ScheduleOperation, ScheduleOperation.id == ScheduleOperationSegment.operation_id
        ).where(
            ScheduleOperation.schedule_run_id == run.id,
            ScheduleOperation.work_centre_id.is_not(None),
        ))
        assert segment is not None
        segment_start = segment.start_at
        segment_end = segment.end_at
        days_to_saturday = (5 - segment.start_at.weekday()) % 7 or 7
        segment.start_at = segment.start_at + timedelta(days=days_to_saturday)
        segment.end_at = segment.end_at + timedelta(days=days_to_saturday)
        assert "segment_outside_working_calendar" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        segment.start_at = segment_start
        segment.end_at = segment_end

        segment_operation = session.get(ScheduleOperation, segment.operation_id)
        assert segment_operation is not None
        centre = session.get(WorkCentre, segment_operation.work_centre_id)
        assert centre is not None
        config_json = run.config_json
        stored_config = json.loads(config_json)
        stored_config["config"]["downtime_windows"] = [{
            "resource_code": centre.code,
            "start": segment_start.isoformat(),
            "end": segment_end.isoformat(),
            "reason": "validator negative test",
        }]
        run.config_json = json.dumps(stored_config)
        assert "segment_during_resource_downtime" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        run.config_json = config_json

        batch = session.scalar(select(ScheduleBatch).where(
            ScheduleBatch.schedule_run_id == run.id
        ))
        assert batch is not None
        starts = batch.planned_start_quantity
        batch.planned_start_quantity = starts + Decimal(1)
        assert "batch_yield_mismatch" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        batch.planned_start_quantity = starts

        segment_sequence = max(
            row.sequence for row in session.scalars(select(ScheduleOperationSegment).where(
                ScheduleOperationSegment.operation_id == segment.operation_id
            ))
        )
        allocated_operation = session.get(ScheduleOperation, segment.operation_id)
        assert allocated_operation is not None
        duplicate = ScheduleOperationSegment(
            operation_id=segment.operation_id,
            sequence=segment_sequence + 1,
            segment_type="processing",
            start_at=segment.start_at,
            end_at=segment.end_at,
            machine_load_hours=allocated_operation.setup_hours + allocated_operation.machine_hours,
            labour_load_hours=allocated_operation.setup_hours + allocated_operation.labour_hours,
        )
        session.add(duplicate)
        session.flush()
        assert "duplicate_operation_allocation" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        session.delete(duplicate)
        session.flush()

        mrp = session.get(MRPRun, run.mrp_run_id)
        assert mrp is not None
        material_plan = session.scalar(select(MRPMaterialPlan).where(
            MRPMaterialPlan.mrp_run_id == mrp.id
        ))
        assert material_plan is not None
        shortage = material_plan.projected_shortage
        proposed = material_plan.proposed_quantity
        material_plan.projected_shortage = Decimal(1)
        material_plan.proposed_quantity = Decimal(0)
        validation = validate_schedule(session, run.id)
        assert "material_readiness_mismatch" in {
            item["code"] for item in validation["violations"]
        }
        assert any("batch-level material allocations" in note
                   for note in validation["unsupported_conditions"])
        material_plan.projected_shortage = shortage
        material_plan.proposed_quantity = proposed


def test_execution_run_generation_and_empty_stock_release_are_idempotent(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "execution-source", "mrp-empty-stock")
        schedule_production(
            session, "execution-schedule", "execution-source", AS_OF, HORIZON,
        )
        before = inventory_snapshot(session, "mrp-empty-stock", AS_OF)
        journal_count = session.scalar(select(func.count()).select_from(JournalEntry))
        session.commit()
        created = create_execution_run(
            session, "execution-test", "execution-schedule",
            config=load_execution_config(),
        )
        replay = create_execution_run(
            session, "execution-test", "execution-schedule",
            config=load_execution_config(),
        )
        assert created["idempotent_replay"] is False
        assert replay["idempotent_replay"] is True
        generated = generate_production_orders(session, "execution-test")
        replayed = generate_production_orders(session, "execution-test")
        assert generated["production_orders_created"] > 0
        assert replayed["idempotent_replay"] is True
        assert session.scalar(select(func.count()).select_from(ProductionMaterialRequirement)) > 0
        execution_run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == "execution-test"
        ))
        assert execution_run is not None
        pegging = session.scalar(select(ProductionOrderPegging).join(
            ProductionOrder,
            ProductionOrder.id == ProductionOrderPegging.production_order_id,
        ).where(ProductionOrder.execution_run_id == execution_run.id))
        assert pegging is not None
        session.add(CustomerStateProjection(
            company_run_id=execution_run.company_simulation_run_id,
            customer_id=session.get(SalesOrder, pegging.order_id).customer_id,
            event_id=None,
            effective_date=AS_OF,
            sequence=1,
            activity_status="active",
            demand_multiplier=Decimal(1),
            relationship_delta=Decimal(0),
            price_sensitivity_multiplier=Decimal(1),
            credit_risk="high",
            credit_restricted=True,
        ))

        session.commit()
        released = release_production_orders(session, "execution-test", AS_OF)
        assert released["orders_released"] == 0
        assert released["blocked_counts"].get("commercially_blocked", 0) > 0
        assert released["inventory_physical_quantity_unchanged"] is True
        assert released["inventory_carrying_value_unchanged"] is True
        event_count = session.scalar(select(func.count()).select_from(ProductionOrderEvent))
        session.commit()
        replay_release = release_production_orders(session, "execution-test", AS_OF)
        assert replay_release["orders_released"] == 0
        assert session.scalar(select(func.count()).select_from(ProductionOrderEvent)) == event_count
        after = inventory_snapshot(session, "mrp-empty-stock", AS_OF)
        assert before["pools"] == after["pools"]
        assert before["locations"] == after["locations"]
        assert session.scalar(select(func.count()).select_from(ProductionReleaseAudit)) == 0
        assert session.scalar(select(func.count()).select_from(ManufacturingExecutionRun)) == 1
        assert validate_production_execution(
            session, "execution-test", AS_OF,
        )["valid"] is True
        assert production_execution_report(
            session, "execution-test", AS_OF,
        )["order_count"] == generated["production_orders_created"]
        assert session.scalar(select(func.count()).select_from(JournalEntry)) == journal_count


def test_execution_release_is_atomic_and_cancellation_releases_stock(mrp_ready):
    with Session(mrp_ready) as session:
        _plan(session, "execution-release-source", "mrp-release-stock")
        schedule_production(
            session, "execution-release-schedule", "execution-release-source", AS_OF, HORIZON,
        )
        session.commit()
        create_execution_run(
            session, "execution-release-test", "execution-release-schedule",
        )
        generate_production_orders(session, "execution-release-test")
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == session.scalar(
                select(ManufacturingExecutionRun.id).where(
                    ManufacturingExecutionRun.name == "execution-release-test"
                )
            )
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        assert orders
        order = orders[0]
        order_id = order.id
        order_reference = order.reference
        requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(["raw_material", "purchased_component"]),
        ).order_by(ProductionMaterialRequirement.sequence)).all()
        assert requirements
        receipt_data = []
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            assert item is not None
            preferred_location_type = (
                "material_storage" if item.category == "raw_materials" else "component_storage"
            )
            location = session.scalar(select(InventoryLocation).join(
                InventoryWarehouse,
                InventoryWarehouse.id == InventoryLocation.warehouse_id,
            ).where(
                InventoryWarehouse.facility_id == requirement.facility_id,
                InventoryLocation.location_type == preferred_location_type,
            ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            if location is None:
                location = session.scalar(select(InventoryLocation).join(
                    InventoryWarehouse,
                    InventoryWarehouse.id == InventoryLocation.warehouse_id,
                ).where(
                    InventoryWarehouse.facility_id == requirement.facility_id,
                    InventoryLocation.location_type == "production_staging",
                ).order_by(InventoryWarehouse.code, InventoryLocation.code))
            assert location is not None
            receipt_data.append((
                item.item_code, requirement.facility_id, location.code,
                requirement.required_quantity,
            ))
        journal_count = session.scalar(select(func.count()).select_from(JournalEntry))
        session.commit()

    first_receipt = receipt_data[0]
    with Session(mrp_ready) as session:
        receive_inventory(
            session, "mrp-release-stock", first_receipt[0], first_receipt[1],
            first_receipt[2], first_receipt[3], Decimal("1.00"), AS_OF,
            "execution-partial-receipt-0", "execution atomicity test",
        )
    with Session(mrp_ready) as session:
        blocked = release_production_orders(
            session, "execution-release-test", AS_OF,
            order_references=[order_reference],
        )
        assert blocked["orders_released"] == 0
        assert session.scalar(select(func.count()).select_from(ProductionMaterialReservation)) == 0
        session.commit()

    for index, (item_code, facility_id, location_code, quantity) in enumerate(receipt_data[1:], start=1):
        with Session(mrp_ready) as session:
            receive_inventory(
                session, "mrp-release-stock", item_code, facility_id, location_code,
                quantity, Decimal("1.00"), AS_OF,
                f"execution-full-receipt-{index}", "execution reservation test",
            )
    with Session(mrp_ready) as session:
        released = release_production_orders(
            session, "execution-release-test", AS_OF,
            order_references=[order_reference],
        )
        assert released["orders_released"] == 1
        assert released["inventory_physical_quantity_unchanged"] is True
        session.commit()
        reservations = session.scalars(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.production_order_id == order_id
        )).all()
        assert len(reservations) == len(receipt_data)
        before_cancel = inventory_snapshot(session, "mrp-release-stock", AS_OF)
        session.commit()

    with Session(mrp_ready) as session:
        requirement = session.scalar(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order_id,
            ProductionMaterialRequirement.bom_line_id.is_not(None),
        ).order_by(ProductionMaterialRequirement.sequence))
        reservation = session.scalar(select(ProductionMaterialReservation).where(
            ProductionMaterialReservation.requirement_id == requirement.id))
        item = session.get(InventoryItem, requirement.inventory_item_id)
        base = requirement.base_quantity
        increment = Decimal(1).scaleb(-(0 if item.countable else item.quantity_scale))
        from decimal import ROUND_CEILING

        assert requirement.required_quantity == (base / (1 - requirement.scrap_rate)).quantize(
            increment, rounding=ROUND_CEILING)
        requirement.required_quantity += increment
        reservation.reserved_quantity += increment
        session.flush()
        validation = validate_production_execution(session, "execution-release-test", AS_OF)
        assert "batch_material_requirement_mismatch" in {
            violation["code"] for violation in validation["violations"]
        }
        session.rollback()

    with Session(mrp_ready) as session:
        cancelled = cancel_released_production_order(
            session, "execution-release-test", order_reference, AS_OF,
            "Test cancellation before production starts",
        )
        assert cancelled["status"] == "cancelled"
        session.commit()
        after_cancel = inventory_snapshot(session, "mrp-release-stock", AS_OF)
        assert before_cancel["pools"] == after_cancel["pools"]
        assert all(row["reserved_quantity"] == 0 for row in after_cancel["locations"])
        validation = validate_production_execution(session, "execution-release-test", AS_OF)
        assert validation["valid"], validation["violations"]
        assert session.scalar(select(func.count()).select_from(JournalEntry)) == journal_count


def test_execution_as_of_report_ignores_future_lifecycle_event(mrp_ready):
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-asof-source-stock",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-asof-base-stock",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-asof-alt-stock",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    with Session(mrp_ready) as session:
        _plan(session, "execution-asof-source", "execution-asof-source-stock")
        schedule_production(
            session, "execution-asof-schedule", "execution-asof-source", AS_OF, HORIZON,
        )
        session.commit()
        create_execution_run(
            session, "execution-asof-base", "execution-asof-schedule",
            inventory_run_key="execution-asof-base-stock",
        )
        generate_production_orders(session, "execution-asof-base")
        create_execution_run(
            session, "execution-asof-test", "execution-asof-schedule",
            inventory_run_key="execution-asof-alt-stock",
            release_policy="commercial_priority",
        )
        generate_production_orders(session, "execution-asof-test")
        order = session.scalar(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == session.scalar(
                select(ManufacturingExecutionRun.id).where(
                    ManufacturingExecutionRun.name == "execution-asof-test"
                )
            )
        ).order_by(ProductionOrder.reference))
        assert order is not None
        order_id = order.id
        execution_run_id = order.execution_run_id
        next_sequence = (session.scalar(select(func.max(ProductionOrderEvent.sequence)).where(
            ProductionOrderEvent.production_order_id == order.id
        )) or 0) + 1
        session.add(ProductionOrderEvent(
            execution_run_id=execution_run_id,
            production_order_id=order_id,
            event_date=AS_OF + timedelta(days=1),
            sequence=next_sequence,
            status="cancelled",
            reason_code="future_test_event",
            source="test_fixture",
            detail_json="{}",
            idempotency_key=f"execution-test-future-event:{order_id}",
        ))
        session.flush()
        report = production_execution_report(session, "execution-asof-test", AS_OF)
        reported_order = next(row for row in report["orders"] if row["reference"] == order.reference)
        assert reported_order["status"] == "awaiting_release"
        assert reported_order["event_count_as_of"] == 1
        base_report = production_execution_report(session, "execution-asof-base", AS_OF)
        assert len(base_report["orders"]) == len(report["orders"])
        assert all(row["status"] == "awaiting_release" for row in base_report["orders"])
        assert session.scalar(select(ManufacturingExecutionRun.inventory_run_id).where(
            ManufacturingExecutionRun.name == "execution-asof-base"
        )) != session.scalar(select(ManufacturingExecutionRun.inventory_run_id).where(
            ManufacturingExecutionRun.name == "execution-asof-test"
        ))
        assert validate_production_execution(
            session, "execution-asof-base", AS_OF,
        )["valid"] is True
        validation = validate_production_execution(session, "execution-asof-test", AS_OF)
        assert "event_outside_execution_horizon" in {
            row["code"] for row in validation["violations"]
        }


def test_matched_production_release_demo_is_run_isolated(mrp_ready):
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-demo-stock-a",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-demo-stock-b",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    with Session(mrp_ready) as session:
        create_inventory_run(
            session, load_config().name, "execution-demo-stock-c",
            date(2026, 1, 1), end_date=date(2026, 6, 30),
        )
    schedules = {}
    with Session(mrp_ready) as session:
        for branch, inventory_key in (
            ("A", "execution-demo-stock-a"),
            ("B", "execution-demo-stock-b"),
            ("C", "execution-demo-stock-c"),
        ):
            mrp_name = f"execution-demo-mrp-{branch}"
            schedule_name = f"execution-demo-schedule-{branch}"
            _plan(session, mrp_name, inventory_key)
            schedule_production(
                session, schedule_name, mrp_name, AS_OF, HORIZON,
            )
            schedules[branch] = schedule_name
        session.commit()
        journal_count = session.scalar(select(func.count()).select_from(JournalEntry))
        session.commit()
        result = run_production_release_demonstration(
            session, schedules, AS_OF, "execution-demo",
        )
        assert result["valid"] is True
        assert result["physical_inventory_mutated"] is False
        assert result["production_executed"] is False
        assert result["accounting_journals_posted"] is False
        assert set(result["branches"]) == {"A", "B", "C"}
        assert all(
            branch["validation"]["valid"]
            for branch in result["branches"].values()
        )
        assert session.scalar(select(func.count()).select_from(JournalEntry)) == journal_count
