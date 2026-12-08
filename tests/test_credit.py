from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit import (
    add_manual_override,
    assess_credit,
    credit_summary,
    generate_demonstration_snapshot,
    reservation_rows,
)
from enterprisesim.commercial.credit_config import CreditConfig, load_credit_config
from enterprisesim.commercial.credit_models import (
    CreditDecision,
    CreditExposureSnapshot,
    CreditRun,
    CreditReservationEvent,
    CustomerCreditExposure,
)
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.order_models import OrderRun, SalesOrder, SalesOrderLine
from enterprisesim.commercial.order_reports import backlog_summary
from enterprisesim.commercial.orders import cancel_order_line, generate_orders
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import load_pricing_config
from enterprisesim.commercial.quotation import generate, simulate_conversion
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture(scope="module")
def credit_reference(
    tmp_path_factory, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("credit") / "credit.db"
    sqlite_database_copy(seeded_database_template, database_path)
    url = f"sqlite:///{database_path.as_posix()}"
    engine = make_engine(url)
    try:
        with Session(engine) as session:
            seed_manufacturing(session, load_config(), load_manufacturing_config())
        with Session(engine) as session:
            activate(session, load_config().name)
        with Session(engine) as session:
            save_simulation(session, load_economic_config(), "baseline", "credit-economics", 42)
        with Session(engine) as session:
            simulate_demand(session, load_config().name, "credit-economics", "credit-demand",
                            date(2026, 1, 1), date(2026, 1, 31), 42, load_demand_config())
        with Session(engine) as session:
            run_pricing(session, "credit-demand", "credit-pricing", load_pricing_config())
        with Session(engine) as session:
            generate(session, "credit-pricing", "credit-quotes", date(2026, 2, 28), load_quotation_config())
            simulate_conversion(session, "credit-quotes", 42)
        with Session(engine) as session:
            generate_orders(session, "credit-quotes", "credit-orders", date(2026, 2, 28))
            generate_orders(session, "credit-quotes", "credit-orders-cancel", date(2026, 2, 28))
            seed_opening_receivables(session, load_config().name)
    finally:
        engine.dispose()
    try:
        yield database_path
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def credit_ready(credit_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup):
    database_path = tmp_path / "credit.db"
    sqlite_database_copy(credit_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def _snapshots(engine):
    with Session(engine) as session:
        for profile in ("healthy", "normal", "distressed"):
            generate_demonstration_snapshot(
                session, load_config().name, f"snapshot-{profile}", date(2025, 12, 31), profile)


def test_credit_config_and_synthetic_snapshot_are_valid_and_exact(credit_ready):
    config = load_credit_config()
    assert set(config.policies) == {"conservative", "balanced", "growth"}
    _snapshots(credit_ready)
    with Session(credit_ready) as session:
        snapshot = session.scalar(select(CreditExposureSnapshot).where(
            CreditExposureSnapshot.name == "snapshot-normal"))
        rows = session.scalars(select(CustomerCreditExposure).where(
            CustomerCreditExposure.snapshot_id == snapshot.id)).all()
        assert snapshot.source == "synthetic_demonstration"
        assert snapshot.reference_amount_gbp == Decimal("12000000.00")
        assert sum((row.current_gbp + row.overdue_1_30_gbp + row.overdue_31_plus_gbp
                    for row in rows), Decimal(0)) == Decimal("12000000.00")
        session.commit()
        with pytest.raises(ValueError, match="different assumptions"):
            generate_demonstration_snapshot(
                session, load_config().name, "snapshot-normal", date(2025, 12, 31),
                "normal", Decimal("11000000.00"))


def test_credit_assessment_is_chronological_reconciled_and_run_isolated(credit_ready):
    _snapshots(credit_ready)
    with Session(credit_ready) as session:
        conservative = assess_credit(
            session, "credit-orders", "snapshot-normal", "credit-conservative",
            "conservative", date(2026, 2, 28))
        balanced = assess_credit(
            session, "credit-orders", "snapshot-normal", "credit-balanced",
            "balanced", date(2026, 2, 28))
        assert conservative["assessed_orders"] == balanced["assessed_orders"]
        report = credit_summary(session, "credit-balanced", date(2026, 2, 28))
        categories = report["decision_categories"]
        assert sum(item["order_count"] for item in categories.values()) == report["eligible_order_count"]
        assert sum(Decimal(item["outstanding_frozen_gbp"]) for item in categories.values()) == Decimal(
            backlog_summary(session, "credit-orders", date(2026, 2, 28))["outstanding_order_value_frozen_gbp"])
        assert report["snapshot_source"] == "synthetic_demonstration"
        assert report["approved_backlog_gbp"] == report["decision_categories"]["approved"][
            "outstanding_frozen_gbp"]
        assert Decimal(report["active_credit_reservation_gbp"]) <= Decimal(report["approved_backlog_gbp"])
        credit_run = session.scalar(select(CreditRun).where(CreditRun.name == "credit-balanced"))
        decisions = session.scalars(select(CreditDecision).where(
            CreditDecision.run_id == credit_run.id).order_by(CreditDecision.id)).all()
        assert len(decisions) == report["eligible_order_count"]
        processed = session.scalars(select(SalesOrder).where(
            SalesOrder.run_id == session.scalar(select(OrderRun.id).where(
                OrderRun.name == "credit-orders"))).order_by(
                    SalesOrder.created_date, SalesOrder.reference, SalesOrder.id)).all()
        decision_orders = [session.get(SalesOrder, decision.order_id) for decision in decisions]
        assert [(order.created_date, order.reference, order.id) for order in decision_orders] == [
            (order.created_date, order.reference, order.id) for order in processed
        ]
        approved_ids = {decision.order_id for decision in decisions if decision.status == "approved"}
        reserved_ids = {item["order_id"] for item in reservation_rows(
            session, "credit-balanced", date(2026, 2, 28))}
        assert reserved_ids == approved_ids
        order_statuses = session.scalars(select(SalesOrder.credit_status).where(
            SalesOrder.run_id == session.scalar(select(OrderRun.id).where(
                OrderRun.name == "credit-orders")))).all()
        assert set(order_statuses) == {"pending_approval"}
        session.commit()
        replay = assess_credit(
            session, "credit-orders", "snapshot-normal", "credit-balanced",
            "balanced", date(2026, 2, 28))
        assert replay["idempotent_replay"]
        session.commit()
        assert assess_credit(
            session, "credit-orders", "snapshot-normal", "credit-balanced",
            "balanced", date(2026, 2, 28))["idempotent_replay"]


def test_credit_snapshot_dates_and_policy_validation(credit_ready):
    _snapshots(credit_ready)
    with Session(credit_ready) as session:
        generate_demonstration_snapshot(
            session, load_config().name, "snapshot-future", date(2026, 2, 27), "normal")
        with pytest.raises(ValueError, match="must predate order activity"):
            assess_credit(session, "credit-orders", "snapshot-future", "credit-invalid-date",
                          "balanced", date(2026, 2, 28))
        invalid = load_credit_config().model_dump()
        invalid["policies"]["balanced"]["risk_rules"]["low"]["max_utilisation"] = Decimal("1.2")
        with pytest.raises(ValueError):
            CreditConfig.model_validate(invalid)


def test_partial_cancellation_releases_only_that_run_reservation(credit_ready):
    _snapshots(credit_ready)
    with Session(credit_ready) as session:
        assess_credit(session, "credit-orders-cancel", "snapshot-normal", "credit-cancel-run",
                      "growth", date(2026, 1, 31))
        reservations = reservation_rows(session, "credit-cancel-run", date(2026, 1, 31))
        candidate = None
        for reservation in reservations:
            line = session.scalar(select(SalesOrderLine).where(
                SalesOrderLine.order_id == reservation["order_id"]))
            if line and line.ordered_quantity > 1:
                candidate = (reservation, line, session.get(SalesOrder, line.order_id))
                break
        assert candidate is not None, "fixture should produce a multi-unit approved order"
        reservation, line, order = candidate
        before = reservation["active_gbp_amount"]
        cancellation_date = max(order.created_date, date(2026, 2, 10))
        order_reference = order.reference
        sku = line.sku
        order_id = order.id
        ordered_quantity = line.ordered_quantity
        session.commit()
    with Session(credit_ready) as session:
        cancel_order_line(session, "credit-orders-cancel", order_reference, sku,
                          cancellation_date, 1, "credit-test")
        after = reservation_rows(session, "credit-cancel-run", cancellation_date)
        active = next(item for item in after if item["order_id"] == order_id)
        assert active["active_gbp_amount"] < before
        assert active["active_quantity"] == ordered_quantity - 1
        events = session.scalars(select(CreditReservationEvent).where(
            CreditReservationEvent.idempotency_key.like("cancellation:%"))).all()
        assert len(events) == 1


def test_manual_override_and_reassessment_are_dated_and_auditable(credit_ready):
    _snapshots(credit_ready)
    with Session(credit_ready) as session:
        assess_credit(session, "credit-orders", "snapshot-normal", "credit-override-run",
                      "conservative", date(2026, 1, 31))
        order = session.scalar(select(SalesOrder).join(OrderRun).where(
            OrderRun.name == "credit-orders", SalesOrder.created_date <= date(2026, 1, 31))
            .order_by(SalesOrder.id))
        reference = order.reference
        order_id = order.id
        session.commit()
    with Session(credit_ready) as session:
        result = add_manual_override(
            session, "credit-override-run", reference, "approved", date(2026, 2, 10),
            "credit.manager", "documented customer guarantee")
        assert result["manual_override"]["status"] == "approved"
        report_before = credit_summary(session, "credit-override-run", date(2026, 2, 9))
        decision = session.scalar(select(CreditDecision).where(
            CreditDecision.run_id == session.scalar(select(CreditRun.id).where(
                CreditRun.name == "credit-override-run")),
                CreditDecision.order_id == order_id,
            CreditDecision.decision_date == date(2026, 2, 10),
        ).order_by(CreditDecision.id.desc()))
        assert decision.status == "approved"
        assert decision.reason_codes_json == '["manual_override"]'
        assert "manual_override" not in report_before["decision_reason_counts"]


def test_credit_work_does_not_change_opening_accounting(credit_ready):
    with Session(credit_ready) as session:
        company = session.scalar(select(Company))
        assert reconcile_opening(session, company.name)["reconciled"]
        assert len(session.scalars(select(JournalEntry)).all()) == 1
        assets = sum((row.debit - row.credit for row in opening_balance_sheet(session, company.id)
                      if row.classification == "asset"), Decimal(0))
        assert assets == Decimal("52000000.00")
