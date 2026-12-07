from datetime import date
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
from enterprisesim.manufacturing.models import ProductProfile
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.mrp.config import MRPConfig, load_mrp_config
from enterprisesim.mrp.models import (
    MRPOrderLine,
    MRPProductionPlan,
    MRPRelease,
    MRPRun,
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
