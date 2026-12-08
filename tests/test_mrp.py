import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from enterprisesim.cli import main
from enterprisesim.commercial.credit import assess_credit, generate_demonstration_snapshot
from enterprisesim.commercial.credit_config import load_credit_config
from enterprisesim.commercial.credit_models import CreditDecision
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.orders import generate_orders
from enterprisesim.commercial.order_models import SalesOrderLine
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import load_pricing_config
from enterprisesim.commercial.quotation import generate, simulate_conversion
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.db import initialize_database, make_engine
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.inventory.models import InventoryItem, InventoryLocation, InventoryWarehouse
from enterprisesim.inventory.reports import inventory_snapshot, reconcile_opening_inventory
from enterprisesim.inventory.service import (
    OPENING_RUN_KEY,
    create_inventory_run,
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
from enterprisesim.seed import seed_database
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
def mrp_ready(tmp_path_factory):
    database_path = tmp_path_factory.mktemp("mrp") / "mrp.db"
    url = f"sqlite:///{database_path.as_posix()}"
    initialize_database(url)
    engine = make_engine(url)
    company = load_config()
    with Session(engine) as session:
        seed_database(session, company)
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
    yield engine
    engine.dispose()


def _plan(session, name="mrp-plan", inventory_run="mrp-empty-stock"):
    return plan_mrp(
        session, name, "mrp-orders", "mrp-credit", inventory_run, AS_OF, HORIZON,
    )


def test_mrp_configuration_cli_and_planning_reconciliation(mrp_ready, capsys):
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
        assert "resource_capacity_exceeded" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
        machine_period.practical_capacity_hours = machine_practical
        labour_practical = labour_period.practical_capacity_hours
        labour_period.practical_capacity_hours = labour_period.allocated_hours - Decimal(".01")
        assert "resource_capacity_exceeded" in {
            item["code"] for item in validate_schedule(session, run.id)["violations"]
        }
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
