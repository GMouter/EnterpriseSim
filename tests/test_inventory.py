from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.inventory.models import (
    InventoryBalance,
    InventoryItem,
    InventoryLocation,
    InventoryMovement,
    InventoryReservationEvent,
    InventoryRun,
    InventoryWarehouse,
    WipBatch,
)
from enterprisesim.inventory.reports import (
    inventory_balance_report,
    inventory_location_report,
    inventory_snapshot,
    inventory_valuation_report,
    inventory_wip_report,
    reconcile_opening_inventory,
)
from enterprisesim.inventory.service import (
    OPENING_DATE,
    OPENING_RUN_KEY,
    adjust_inventory,
    create_inventory_run,
    issue_inventory,
    quarantine_inventory,
    receive_inventory,
    release_inventory_reservation,
    release_quarantined_inventory,
    reserve_inventory,
    seed_opening_inventory,
    transfer_inventory,
)
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.models import FactoryProfile, ProductProfile
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry, Product
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture(scope="module")
def inventory_reference(
    tmp_path_factory, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("inventory") / "inventory.db"
    sqlite_database_copy(seeded_database_template, database_path)
    url = f"sqlite:///{database_path.as_posix()}"
    engine = make_engine(url)
    config = load_config()
    with Session(engine) as session:
        seed_manufacturing(session, config, load_manufacturing_config())
    with Session(engine) as session:
        activate(session, config.name)
    with Session(engine) as session:
        seed_opening_receivables(session, config.name)
    with Session(engine) as session:
        seed_opening_inventory(session, config.name)
    engine.dispose()
    try:
        yield database_path
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def inventory_demo(inventory_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup):
    database_path = tmp_path / "inventory.db"
    sqlite_database_copy(inventory_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _company_and_facility(session: Session) -> tuple[str, int]:
    company = session.scalar(select(Company).where(
        Company.name == "Meridian Industrial Systems Ltd"))
    facility_id = session.scalar(select(FactoryProfile.facility_id).where(
        FactoryProfile.code == "A"))
    return company.name, facility_id


def _run(engine, key: str, start: date = date(2026, 1, 1)) -> int:
    with Session(engine) as session:
        company, _ = _company_and_facility(session)
        session.commit()
        return create_inventory_run(session, company, key, start)


def _item_and_location(engine, *, fractional: bool = False) -> tuple[str, int, str]:
    with Session(engine) as session:
        company, facility_id = _company_and_facility(session)
        item = session.scalar(
            select(InventoryItem)
            .where(InventoryItem.company_id == session.scalar(
                select(Company.id).where(Company.name == company)))
            .where(InventoryItem.source_type == "material")
            .where(InventoryItem.countable.is_(not fractional))
            .order_by(InventoryItem.item_code)
        )
        assert item is not None
        location_type = (
            "material_storage" if item.category == "raw_materials" else "component_storage"
        )
        location = session.scalar(
            select(InventoryLocation)
            .join(InventoryWarehouse, InventoryWarehouse.id == InventoryLocation.warehouse_id)
            .where(
                InventoryWarehouse.facility_id == facility_id,
                InventoryLocation.location_type == location_type,
            )
        )
        assert location is not None
        return item.item_code, facility_id, location.code


def _pool(engine, run_key: str, item_code: str, facility_id: int) -> tuple[Decimal, Decimal]:
    with Session(engine) as session:
        run = session.scalar(select(InventoryRun).where(InventoryRun.run_key == run_key))
        item = session.scalar(select(InventoryItem).where(InventoryItem.item_code == item_code))
        balance = session.scalar(select(InventoryBalance).where(
            InventoryBalance.run_id == run.id,
            InventoryBalance.item_id == item.id,
            InventoryBalance.facility_id == facility_id,
        ))
        if balance is None:
            return Decimal(0), Decimal(0)
        return balance.quantity, balance.carrying_value


def test_opening_inventory_reconciles_and_is_idempotent(inventory_demo):
    engine = inventory_demo
    with Session(engine) as session:
        company, _ = _company_and_facility(session)
        journal_count = session.scalar(select(func.count(JournalEntry.id)))
        opening = opening_balance_sheet(session, session.scalar(
            select(Company.id).where(Company.name == company)))
        assets = sum(
            (row.debit - row.credit for row in opening if row.classification == "asset"),
            Decimal(0),
        )
        assert assets == Decimal("52000000.00")
        receivables = reconcile_opening(session, company)
        assert receivables["reconciled"] is True
        assert receivables["count"] == 150
        assert receivables["subledger_gbp"] == "12000000.00"
    with Session(engine) as session:
        first = reconcile_opening_inventory(session, company)
        assert first["reconciled"] is True
        assert first["total_gbp"] == "12000000.00"
        assert first["movement_count"] == 115
        assert first["pool_count"] == 115
        assert first["warehouse_location_count"] == 14
        assert first["wip_batch_count"] == 21
        with pytest.raises(ValueError, match="outside the run"):
            inventory_snapshot(session, OPENING_RUN_KEY, date(2026, 1, 1))
        with pytest.raises(ValueError, match="outside the run"):
            inventory_wip_report(session, OPENING_RUN_KEY, date(2026, 1, 1))
        stock = inventory_balance_report(session, OPENING_RUN_KEY, OPENING_DATE)
        assert stock["pool_count"] == 115
        assert stock["location_balances"]
        assert all(row["available_quantity"] == row["quantity"]
                   for row in stock["location_balances"])
    with Session(engine) as session:
        second = seed_opening_inventory(session, company)
        assert second["reconciled"] is True
        assert session.scalar(select(func.count(InventoryMovement.id))) == 115
        assert session.scalar(select(func.count(JournalEntry.id))) == journal_count
    with Session(engine) as session:
        movement = session.scalar(select(InventoryMovement).where(
            InventoryMovement.movement_type == "opening"))
        movement.reason = "tamper attempt"
        with pytest.raises(ValueError, match="immutable"):
            session.flush()
        session.rollback()


def test_opening_inventory_items_wip_and_location_master(inventory_demo):
    with Session(inventory_demo) as session:
        company, _ = _company_and_facility(session)
        company_id = session.scalar(select(Company.id).where(Company.name == company))
        items = session.scalars(select(InventoryItem).where(
            InventoryItem.company_id == company_id)).all()
        assert len(items) == 105
        service_ids = set(session.scalars(select(Product.id).join(ProductProfile).where(
            ProductProfile.product_type == "service")))
        assert not any(item.product_id in service_ids for item in items if item.product_id is not None)
        fractional = [item for item in items if not item.countable]
        assert fractional and all(item.quantity_scale > 0 for item in fractional)

        report = inventory_location_report(session)
        assert report["warehouse_count"] == 2
        assert report["location_count"] == 14
        assert {row["location_type"] for row in report["locations"]} == {
            "material_storage", "component_storage", "production_staging",
            "work_in_progress", "finished_goods", "quality_quarantine", "dispatch_staging",
        }

        wip = inventory_wip_report(session, OPENING_RUN_KEY, OPENING_DATE)
        assert wip["batch_count"] == 21
        assert wip["by_stage_gbp"] == {"legacy_stage_unrecorded": "3000000.00"}
        assert all(row["material_cost_gbp"] == "0.00" for row in wip["batches"])
        assert all(row["labour_cost_gbp"] == "0.00" for row in wip["batches"])
        assert all(
            row["unallocated_legacy_cost_gbp"] == row["carrying_value_gbp"]
            for row in wip["batches"]
        )

        valuation = inventory_valuation_report(session, OPENING_RUN_KEY, OPENING_DATE)
        assert valuation["by_control_account_gbp"] == {
            "1200": "4000000.00", "1210": "3000000.00", "1220": "5000000.00",
        }
        assert valuation["by_category_gbp"]["raw_materials"] != valuation["by_category_gbp"].get(
            "purchased_components", "0.00")
        assert sum(
            (Decimal(value) for value in valuation["by_facility_gbp"].values()),
            Decimal(0),
        ) == Decimal("12000000.00")


def test_weighted_average_issue_transfer_and_historical_as_of(inventory_demo):
    engine = inventory_demo
    item_code, facility_id, storage_code = _item_and_location(engine)
    _run(engine, "movement-wac")
    with Session(engine) as session:
        first = receive_inventory(
            session, "movement-wac", item_code, facility_id, storage_code,
            Decimal(10), Decimal("2.00"), date(2026, 1, 1), "receipt-1", "first receipt",
        )
        same = receive_inventory(
            session, "movement-wac", item_code, facility_id, storage_code,
            Decimal(10), Decimal("2.00"), date(2026, 1, 1), "receipt-1", "first receipt",
        )
        assert same == first
        receive_inventory(
            session, "movement-wac", item_code, facility_id, storage_code,
            Decimal(10), Decimal("4.00"), date(2026, 1, 2), "receipt-2", "second receipt",
        )
    qty, value = _pool(engine, "movement-wac", item_code, facility_id)
    assert (qty, value) == (Decimal(20), Decimal("60.00"))

    with Session(engine) as session:
        before_issue = inventory_snapshot(session, "movement-wac", date(2026, 1, 1))
        assert before_issue["pools"][0]["quantity"] == Decimal(10)
        assert before_issue["pools"][0]["carrying_value_gbp"] == Decimal("20.00")
        session.commit()
        issue_id = issue_inventory(
            session, "movement-wac", item_code, facility_id, storage_code,
            Decimal(5), date(2026, 1, 3), "issue-1", "production issue",
        )
        issue = session.get(InventoryMovement, issue_id)
        assert issue.carrying_value == Decimal("15.00")
        session.commit()
        with pytest.raises(ValueError, match="available"):
            issue_inventory(
                session, "movement-wac", item_code, facility_id, storage_code,
                Decimal(99), date(2026, 1, 3), "issue-invalid", "over issue",
            )
        assert session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.run_id == issue.run_id)) == 3
        session.commit()

    with Session(engine) as session:
        transfer_inventory(
            session, "movement-wac", item_code, facility_id,
            storage_code, f"A-PROD", Decimal(2), date(2026, 1, 4),
            "transfer-1", "stage stock",
        )
        assert _pool(engine, "movement-wac", item_code, facility_id) == (
            Decimal(15), Decimal("45.00"))
        issue_inventory(
            session, "movement-wac", item_code, facility_id, storage_code,
            Decimal(13), date(2026, 1, 5), "issue-remainder-1", "consume remaining storage",
        )
        issue_inventory(
            session, "movement-wac", item_code, facility_id, "A-PROD",
            Decimal(2), date(2026, 1, 6), "issue-remainder-2", "consume staged stock",
        )
        assert _pool(engine, "movement-wac", item_code, facility_id) == (
            Decimal(0), Decimal("0.00"))
        assert session.scalar(select(func.count(JournalEntry.id))) == 1


def test_reservations_release_partially_and_runs_are_isolated(inventory_demo):
    engine = inventory_demo
    item_code, facility_id, storage_code = _item_and_location(engine)
    _run(engine, "reservation-a")
    _run(engine, "reservation-b")
    with Session(engine) as session:
        receive_inventory(
            session, "reservation-a", item_code, facility_id, storage_code,
            Decimal(10), Decimal("5.00"), date(2026, 1, 1), "receipt", "opening demonstration stock",
        )
        reservation_id = reserve_inventory(
            session, "reservation-a", item_code, facility_id, storage_code,
            "order-line-1", "SO-1/LINE-1", Decimal(4), date(2026, 1, 2), "order allocation",
        )
        duplicate_id = reserve_inventory(
            session, "reservation-a", item_code, facility_id, storage_code,
            "order-line-1", "SO-1/LINE-1", Decimal(4), date(2026, 1, 2), "order allocation",
        )
        assert duplicate_id == reservation_id
        with pytest.raises(ValueError, match="available"):
            reserve_inventory(
                session, "reservation-a", item_code, facility_id, storage_code,
                "too-large", "SO-2/LINE-1", Decimal(7), date(2026, 1, 2), "over reserve",
            )
        release_inventory_reservation(
            session, "reservation-a", "order-line-1", Decimal(1), date(2026, 1, 3),
            "release-1", "partial cancellation",
        )
        receipt_id = receive_inventory(
            session, "reservation-a", item_code, facility_id, storage_code,
            Decimal(1), Decimal("5.00"), date(2026, 1, 4), "receipt-after-release",
            "later demonstration receipt",
        )
        repeated_release_id = release_inventory_reservation(
            session, "reservation-a", "order-line-1", Decimal(1), date(2026, 1, 3),
            "release-1", "partial cancellation",
        )
        assert receipt_id
        assert repeated_release_id == session.scalar(select(InventoryReservationEvent.id).where(
            InventoryReservationEvent.idempotency_key == "release-1"))
        snapshot = inventory_snapshot(session, "reservation-a", date(2026, 1, 3))
        location = snapshot["locations"][0]
        assert location["reserved_quantity"] == Decimal(3)
        assert location["available_quantity"] == Decimal(7)
        assert _pool(engine, "reservation-a", item_code, facility_id) == (
            Decimal(11), Decimal("55.00"))
        assert inventory_snapshot(session, "reservation-b", date(2026, 1, 3))["pools"] == []

    with Session(engine) as session:
        event = session.scalar(select(InventoryReservationEvent).where(
            InventoryReservationEvent.run_id == session.scalar(
                select(InventoryRun.id).where(InventoryRun.run_key == "reservation-a"))))
        event.reason = "tamper attempt"
        with pytest.raises(ValueError, match="immutable"):
            session.flush()
        session.rollback()


def test_quarantine_release_fractional_quantities_and_no_negative_stock(inventory_demo):
    engine = inventory_demo
    item_code, facility_id, storage_code = _item_and_location(engine)
    fractional_item, _, fractional_location = _item_and_location(engine, fractional=True)
    _run(engine, "movement-quarantine")
    with Session(engine) as session:
        receive_inventory(
            session, "movement-quarantine", item_code, facility_id, storage_code,
            Decimal(10), Decimal("2.00"), date(2026, 1, 1), "receipt", "receipt",
        )
        quarantine_inventory(
            session, "movement-quarantine", item_code, facility_id, storage_code,
            "A-QA", Decimal(4), date(2026, 1, 2), "quarantine-1", "quality hold",
        )
        with pytest.raises(ValueError, match="available"):
            issue_inventory(
                session, "movement-quarantine", item_code, facility_id, "A-QA",
                Decimal(1), date(2026, 1, 2), "issue-quarantined", "blocked issue",
            )
        release_quarantined_inventory(
            session, "movement-quarantine", item_code, facility_id, "A-QA",
            storage_code, Decimal(2), date(2026, 1, 3), "release-qa", "inspection passed",
        )
        before_release = inventory_snapshot(session, "movement-quarantine", date(2026, 1, 2))
        quarantine_row = next(row for row in before_release["locations"] if row["location_type"] == "quality_quarantine")
        assert quarantine_row["stock_condition"] == "quarantined"
        assert quarantine_row["available_quantity"] == 0
        after_release = inventory_snapshot(session, "movement-quarantine", date(2026, 1, 3))
        assert next(row for row in after_release["locations"] if row["location_type"] == "quality_quarantine")[
            "quantity"] == Decimal(2)
        assert _pool(engine, "movement-quarantine", item_code, facility_id) == (
            Decimal(10), Decimal("20.00"))
    with Session(engine) as session:
        with pytest.raises(ValueError, match="immutable"):
            issue_inventory(
                session, OPENING_RUN_KEY, item_code, facility_id, storage_code,
                Decimal(1), OPENING_DATE, "opening-issue", "must not mutate canonical opening",
            )

    _run(engine, "fractional-run")
    with Session(engine) as session:
        receive_inventory(
            session, "fractional-run", fractional_item, facility_id, fractional_location,
            Decimal("1.234567"), Decimal("3.25"), date(2026, 1, 1),
            "fractional-receipt", "fractional material receipt",
        )
        adjust_inventory(
            session, "fractional-run", fractional_item, facility_id, fractional_location,
            Decimal("1.000000"), date(2026, 1, 2), "positive-adjustment",
            "found quantity", Decimal("3.25"),
        )
        with pytest.raises(ValueError, match="negative"):
            adjust_inventory(
                session, "fractional-run", fractional_item, facility_id, fractional_location,
                Decimal("-3.000000"), date(2026, 1, 3), "negative-adjustment",
                "remove unavailable quantity",
            )
    assert _pool(engine, "fractional-run", fractional_item, facility_id) == (
        Decimal("2.234567"), Decimal("7.26"))


def test_invalid_precision_and_adjustment_are_atomic(inventory_demo):
    engine = inventory_demo
    fractional_item, facility_id, location_code = _item_and_location(engine, fractional=True)
    countable_item, _, countable_location = _item_and_location(engine)
    _run(engine, "movement-validation")
    with Session(engine) as session:
        with pytest.raises(ValueError, match="decimal places"):
            receive_inventory(
                session, "movement-validation", countable_item, facility_id, countable_location,
                Decimal("1.5"), Decimal("2.00"), date(2026, 1, 1), "fractional-count", "invalid",
            )
        run = session.scalar(select(InventoryRun).where(
            InventoryRun.run_key == "movement-validation"))
        assert session.scalar(select(func.count(InventoryMovement.id)).where(
            InventoryMovement.run_id == run.id)) == 0
        session.commit()
        receive_inventory(
            session, "movement-validation", fractional_item, facility_id, location_code,
            Decimal("2.000000"), Decimal("2.00"), date(2026, 1, 1), "valid-receipt", "receipt",
        )
        with pytest.raises(ValueError, match="negative"):
            adjust_inventory(
                session, "movement-validation", fractional_item, facility_id, location_code,
                Decimal("-3.000000"), date(2026, 1, 2), "invalid-adjustment", "negative stock",
            )
        assert _pool(engine, "movement-validation", fractional_item, facility_id) == (
            Decimal("2.000000"), Decimal("4.00"))
