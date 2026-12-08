import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import PurchaseRequest
from enterprisesim.commercial.order_models import (
    OrderRun,
    SalesOrder,
    SalesOrderCancellation,
    SalesOrderEvent,
    SalesOrderLine,
)
from enterprisesim.commercial.order_reports import backlog_summary, capacity_exposure
from enterprisesim.commercial.orders import cancel_order_line, generate_orders, order_rows, set_credit_status
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import load_pricing_config
from enterprisesim.commercial.pricing_models import PriceProposal
from enterprisesim.commercial.quotation import generate, simulate_conversion
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.quotation_models import Quotation
from enterprisesim.commercial.quotation_reports import summary as quotation_summary
from enterprisesim.config import load_config
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture
def ready_orders(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    with Session(seeded) as session:
        activate(session, load_config().name)
    with Session(seeded) as session:
        save_simulation(session, load_economic_config(), "baseline", "base", 42)
    with Session(seeded) as session:
        simulate_demand(session, load_config().name, "base", "demand",
                        date(2026, 1, 1), date(2026, 1, 31), 42, load_demand_config())
    with Session(seeded) as session:
        run_pricing(session, "demand", "reference", load_pricing_config())
    with Session(seeded) as session:
        generate(session, "reference", "quotes", date(2026, 2, 28), load_quotation_config())
        simulate_conversion(session, "quotes", 42)
    return seeded


def test_order_generation_reconciles_accepted_quotes_and_is_idempotent(ready_orders):
    with Session(ready_orders) as session:
        original_requests = [(request.id, request.quantity, request.reference_value)
                             for request in session.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
        quotes = quotation_summary(session, "quotes", date(2026, 2, 28))
        accepted = quotes["statuses"]["accepted"]
        session.commit()
        created = generate_orders(session, "quotes", "orders", date(2026, 2, 28))
        replay = generate_orders(session, "quotes", "orders", date(2026, 2, 28))
        assert created["created_orders"] == accepted["count"]
        assert Decimal(created["frozen_gbp_order_value"]) == Decimal(accepted["value_gbp"])
        assert replay["idempotent_replay"] is True
        run, rows = order_rows(session, "orders", date(2026, 2, 28))
        assert len(rows) == accepted["count"]
        assert all(row["credit_status"] == "pending_approval" for row in rows)
        assert all(row["fulfilment_status"] == "unfulfilled" for row in rows)
        assert all(row["commercial_status"] == "open" for row in rows)
        assert all(row["ordered_quantity"] == row["outstanding_quantity"] for row in rows)
        assert all(row["indicative_planned_delivery_date"] >= row["created_date"] for row in rows)
        assert {row["currency"] for row in rows} == {"GBP", "EUR", "USD"}
        assert all(row["original_fx_rate"] > 0 and row["fx_observation_date"] <= row["created_date"]
                   for row in rows)
        assert original_requests == [(request.id, request.quantity, request.reference_value)
                                     for request in session.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
        for row in rows[:20]:
            quote = session.get(Quotation, row["quotation_id"])
            proposal = session.get(PriceProposal, row["proposal_id"])
            snapshot = json.loads(quote.snapshot_json)
            priced = json.loads(proposal.result_json)
            assert row["ordered_quantity"] == snapshot["quantity"] == priced["quantity"]
            assert row["transaction_total"] == Decimal(snapshot["offered_total"]) == Decimal(priced["transaction_total"])
        session.commit()
        other = generate_orders(session, "quotes", "orders-alternative", date(2026, 2, 28))
        assert other["created_orders"] == accepted["count"]
        assert session.scalar(select(OrderRun.id).where(OrderRun.id == run.id)) is not None
        company = session.scalar(select(Company))
        assert sum((row.debit for row in opening_balance_sheet(session, company.id)
                    if row.classification == "asset"), Decimal(0)) == Decimal("52000000")
        assert len(session.scalars(select(JournalEntry)).all()) == 1


def test_cancellation_and_credit_events_are_as_of_and_quantity_safe(ready_orders):
    with Session(ready_orders) as session:
        generate_orders(session, "quotes", "orders", date(2026, 2, 28))
        line = session.scalar(select(SalesOrderLine).join(SalesOrder).where(SalesOrder.run_id == 1))
        order = session.get(SalesOrder, line.order_id)
        event_date = max(order.created_date, date(2026, 2, 20))
        quantity = 1
        order_reference, sku = order.reference, line.sku
        order_id, line_id, line_quantity = order.id, line.id, line.ordered_quantity
        run, before = order_rows(session, "orders", event_date - timedelta(days=1))
        was_visible = any(row["order_id"] == order_id for row in before)
        assert was_visible is (order.created_date < event_date)
        session.commit()
    with Session(ready_orders) as session:
        cancel_order_line(session, "orders", order_reference, sku, event_date, quantity, "customer_request")
        set_credit_status(session, "orders", order_reference, "released", event_date, "manual_review")
        assert session.scalar(select(SalesOrderCancellation.id).where(
            SalesOrderCancellation.order_line_id == line_id)) is not None
        session.commit()
        with pytest.raises(ValueError, match="exceeds outstanding"):
            cancel_order_line(session, "orders", order_reference, sku, event_date,
                              line_quantity, "over_cancel")
        session.rollback()
    with Session(ready_orders) as session:
        _, before_cancel = order_rows(session, "orders", event_date - timedelta(days=1))
        _, after_cancel = order_rows(session, "orders", event_date)
        earlier = next((row for row in before_cancel if row["order_id"] == order_id), None)
        later = next(row for row in after_cancel if row["order_id"] == order_id)
        if earlier is not None:
            assert earlier["cancelled_quantity"] == 0
        assert later["cancelled_quantity"] == 1
        assert later["ordered_quantity"] == later["cancelled_quantity"] + later["outstanding_quantity"]
        assert later["credit_status"] == "released"
        assert later["commercial_status"] == ("cancelled" if line_quantity == 1 else "open")


def test_order_rows_batches_temporal_events_and_isolates_runs(ready_orders):
    with Session(ready_orders) as session:
        generate_orders(session, "quotes", "orders", date(2026, 2, 28))
        generate_orders(session, "quotes", "other", date(2026, 2, 28))
        line = session.scalar(select(SalesOrderLine).join(SalesOrder).join(OrderRun).where(
            OrderRun.name == "orders", SalesOrderLine.ordered_quantity >= 3).order_by(SalesOrderLine.id))
        assert line is not None
        order = session.get(SalesOrder, line.order_id)
        event_date = max(order.created_date, date(2026, 2, 20))
        session.add_all([
            SalesOrderEvent(order_id=order.id, event_date=event_date, event_type="credit_status",
                            value="released", reason="first"),
            SalesOrderEvent(order_id=order.id, event_date=event_date, event_type="credit_status",
                            value="on_hold", reason="second"),
            SalesOrderEvent(order_id=order.id, event_date=date(2026, 2, 28), event_type="credit_status",
                            value="released", reason="future"),
            SalesOrderCancellation(order_line_id=line.id, event_date=event_date, quantity=1, reason="partial"),
            SalesOrderCancellation(order_line_id=line.id, event_date=date(2026, 2, 28), quantity=1, reason="future"),
        ])
        session.flush()
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement.lower())

        event.listen(ready_orders, "before_cursor_execute", capture)
        try:
            _, rows = order_rows(session, "orders", event_date)
        finally:
            event.remove(ready_orders, "before_cursor_execute", capture)
        target = next(row for row in rows if row["order_id"] == order.id)
        assert target["credit_status"] == "on_hold"
        assert target["cancelled_quantity"] == 1
        for table in ("sales_order_lines", "sales_order_events", "sales_order_cancellations"):
            assert sum(f"from {table}" in statement for statement in statements) == 1
        _, earlier = order_rows(session, "orders", event_date - timedelta(days=1))
        assert all(row["order_id"] != order.id or row["cancelled_quantity"] == 0 for row in earlier)
        _, later = order_rows(session, "orders", date(2026, 2, 28))
        assert next(row for row in later if row["order_id"] == order.id)["cancelled_quantity"] == 2
        _, other = order_rows(session, "other", date(2026, 2, 28))
        assert all(row["cancelled_quantity"] == 0 and row["credit_status"] == "pending_approval" for row in other)


def test_backlog_and_capacity_reports_are_read_only(ready_orders):
    with Session(ready_orders) as session:
        generate_orders(session, "quotes", "orders", date(2026, 2, 28))
        report = backlog_summary(session, "orders", date(2026, 2, 28))
        assert Decimal(report["gross_order_intake_frozen_gbp"]) == Decimal(
            report["net_order_intake_frozen_gbp"])
        assert Decimal(report["outstanding_order_value_frozen_gbp"]) == Decimal(
            report["gross_order_intake_frozen_gbp"])
        assert report["credit_backlog"]["pending_approval"]["order_count"] == report["order_lines"]
        exposure = capacity_exposure(session, "orders", date(2026, 2, 28))
        assert exposure["basis"] == "gross indicative outstanding manufacturing requirements"
        assert set(exposure["product_types"]) <= {"manufactured", "resale", "service"}
        assert exposure["machine_hours_by_work_centre"]
        assert exposure["direct_labour_hours_by_facility"]
        assert len(session.scalars(select(JournalEntry)).all()) == 1
