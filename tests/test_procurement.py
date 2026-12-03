from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.cli import main
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.inventory.reports import reconcile_opening_inventory
from enterprisesim.inventory.service import seed_opening_inventory
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.procurement.config import load_procurement_config
from enterprisesim.procurement.models import (
    GoodsReceipt,
    InventoryReceiptPosting,
    ProcurementRun,
    SupplierCommercialProfile,
)
from enterprisesim.procurement.reports import compare_procurement_strategies
from enterprisesim.procurement.service import (
    process_goods_receipts,
    run_procurement_demonstration,
    seed_supplier_commercial_profiles,
)
from enterprisesim.reports import opening_balance_sheet


def test_procurement_cli_validates_configuration(capsys):
    assert main(["validate-procurement-config"]) == 0
    assert "procurement-synthetic-v1" in capsys.readouterr().out


def _procurement_ready(engine):
    config = load_config()
    with Session(engine) as session:
        seed_manufacturing(session, config, load_manufacturing_config())
    with Session(engine) as session:
        activate(session, config.name)
    with Session(engine) as session:
        save_simulation(session, load_economic_config(), "baseline", "procurement-economics", 3502026)
    with Session(engine) as session:
        seed_opening_receivables(session, config.name)
    with Session(engine) as session:
        seed_opening_inventory(session, config.name)


def test_supplier_profiles_are_versioned_and_idempotent(seeded):
    config = load_procurement_config()
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    with Session(seeded) as session:
        first = seed_supplier_commercial_profiles(session, load_config().name, config)
    with Session(seeded) as session:
        second = seed_supplier_commercial_profiles(session, load_config().name, config)
        count = session.scalar(select(func.count(SupplierCommercialProfile.id)))
        assert first["created"] > 0
        assert second["created"] == 0
        assert session.scalar(select(func.count(SupplierCommercialProfile.id))) == count


def test_matched_procurement_demo_receipts_are_isolated_and_non_accounting(seeded):
    _procurement_ready(seeded)
    with Session(seeded) as session:
        company = session.scalar(select(Company).where(
            Company.name == "Meridian Industrial Systems Ltd"))
        company_name = company.name
        journal_count = session.scalar(select(func.count(JournalEntry.id)))
        opening = opening_balance_sheet(session, company.id)
        assert sum(
            (row.debit - row.credit for row in opening if row.classification == "asset"),
            Decimal(0),
        ) == Decimal("52000000.00")
        opening_inventory = reconcile_opening_inventory(session, company.name)
        assert opening_inventory["reconciled"] is True
        opening_receivables = reconcile_opening(session, company.name)
        assert opening_receivables["reconciled"] is True
        assert opening_receivables["subledger_gbp"] == "12000000.00"

        session.commit()
        result = run_procurement_demonstration(
            session, company_name, "procurement-economics", "procurement-test",
        )
        runs = result["runs"]
        assert len(runs) == 3
        assert result["comparison"]["matched_requisition_population"] is True
        assert {row["requisition_count"] for row in runs} == {12}
        assert all(row["purchase_order_count"] > 0 for row in runs)
        assert all(row["accepted_quantity"] != "0" for row in runs)
        procurement_runs = session.scalars(select(ProcurementRun).where(
            ProcurementRun.name.like("procurement-test-%")
        )).all()
        assert len({row.inventory_run_id for row in procurement_runs}) == 3
        assert session.scalar(select(func.count(GoodsReceipt.id))) > 0
        assert session.scalar(select(func.count(InventoryReceiptPosting.id))) > 0
        assert session.scalar(select(func.count(JournalEntry.id))) == journal_count

        comparison = compare_procurement_strategies(
            session,
            ["procurement-test-cost-focused", "procurement-test-balanced",
             "procurement-test-resilience-focused"],
            date(2026, 3, 31),
        )
        assert comparison["matched_requisition_population"] is True
        assert len(comparison["strategies"]) == 3
        for run in session.scalars(select(ProcurementRun)):
            assert run.inventory_run_id is not None
        session.commit()
        assert reconcile_opening_inventory(session, company_name)["total_gbp"] == "12000000.00"
        assert reconcile_opening(session, company_name)["subledger_gbp"] == "12000000.00"
        assert session.scalar(select(func.count(JournalEntry.id))) == journal_count

    with Session(seeded) as session:
        for strategy in ("cost-focused", "balanced", "resilience-focused"):
            replay = process_goods_receipts(
                session, f"procurement-test-{strategy}", date(2026, 3, 31),
            )
            assert replay["goods_receipts_posted"] == 0
            assert replay["idempotent_replay"] is True
        assert session.scalar(select(func.count(InventoryReceiptPosting.id))) > 0
