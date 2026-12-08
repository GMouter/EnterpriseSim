from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit import assess_credit, credit_summary, generate_demonstration_snapshot
from enterprisesim.commercial.credit_models import CreditDecision, CreditRun
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import CompanySimulationRun, ExpectedDemand
from enterprisesim.commercial.event_config import (
    InjectedCommercialEvent,
    load_commercial_event_config,
)
from enterprisesim.commercial.event_models import CommercialEvent, ContractDemand
from enterprisesim.commercial.event_reports import compare_event_scenarios
from enterprisesim.commercial.events import (
    customer_state_at,
    event_random_stream,
    event_rows,
    generate_stochastic_events,
)
from enterprisesim.commercial.order_models import OrderRun
from enterprisesim.commercial.orders import cancel_order_line, generate_orders
from enterprisesim.commercial.order_models import SalesOrder, SalesOrderLine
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
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, Customer, JournalEntry, Product
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture(scope="module")
def event_demo_reference(
    tmp_path_factory, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("commercial-events") / "events.db"
    sqlite_database_copy(seeded_database_template, database_path)
    url = f"sqlite:///{database_path.as_posix()}"
    engine = make_engine(url)
    config = load_config()
    with Session(engine) as session:
        seed_manufacturing(session, config, load_manufacturing_config())
    with Session(engine) as session:
        activate(session, config.name)
    with Session(engine) as session:
        save_simulation(session, load_economic_config(), "baseline", "events-economics", 42)

    with Session(engine) as session:
        customers = {
            profile.code: profile.customer_id
            for profile in session.scalars(select(CustomerProfile)).all()
        }
        products = {
            profile.sku: profile.product_id
            for profile in session.scalars(select(ProductProfile)).all()
        }
        assert all(f"CUS-{number:03d}" in customers for number in range(1, 7))
        assert "SKU-001" in products
        company = session.scalar(select(Company).where(Company.name == config.name))
        assert company is not None
        events = [
            InjectedCommercialEvent(
                event_id="expand-customer-1", event_type="customer_expansion",
                customer_code="CUS-001", effective_date=date(2026, 1, 15),
                end_date=date(2026, 2, 15), severity=Decimal("0.2500"),
                reason_code="test_expansion",
            ),
            InjectedCommercialEvent(
                event_id="lose-customer-2", event_type="customer_loss",
                customer_code="CUS-002", effective_date=date(2026, 2, 1),
                reason_code="test_loss",
            ),
            InjectedCommercialEvent(
                event_id="contract-customer-3", event_type="major_contract_award",
                customer_code="CUS-003", product_sku="SKU-001",
                effective_date=date(2026, 1, 1), end_date=date(2026, 3, 31),
                parameters={"monthly_quantity": 30}, reason_code="test_contract",
            ),
            InjectedCommercialEvent(
                event_id="insolvency-customer-4", event_type="customer_insolvency",
                customer_code="CUS-004", effective_date=date(2026, 2, 1),
                severity=Decimal("1.0000"), reason_code="test_insolvency",
            ),
            InjectedCommercialEvent(
                event_id="competition-customer-5", event_type="competitive_pressure",
                customer_code="CUS-005", effective_date=date(2026, 1, 1),
                end_date=date(2026, 2, 28), severity=Decimal("0.2000"),
                reason_code="test_competition",
            ),
            InjectedCommercialEvent(
                event_id="acquire-customer-6", event_type="customer_acquisition",
                customer_code="CUS-006", effective_date=date(2026, 3, 1),
                severity=Decimal("0.1500"), reason_code="test_acquisition",
            ),
        ]
        opening = opening_balance_sheet(session, company.id)
        opening_assets = sum(
            (row.debit - row.credit for row in opening if row.classification == "asset"), Decimal(0))
        journal_count_before = session.scalar(select(func.count(JournalEntry.id)))
        session.commit()
        seed_opening_receivables(session, config.name)
        receivables_before = reconcile_opening(session, config.name)
        assert receivables_before["reconciled"]
        session.commit()
        simulate_demand(
            session, config.name, "events-economics", "events-baseline",
            date(2026, 1, 1), date(2026, 3, 31), 42, load_demand_config(),
        )
        simulate_demand(
            session, config.name, "events-economics", "events-injected",
            date(2026, 1, 1), date(2026, 3, 31), 42, load_demand_config(),
            injected_events=events,
        )
        journal_count_after_demand = session.scalar(select(func.count(JournalEntry.id)))
        session.commit()

    for demand_name, suffix in (("events-baseline", "baseline"), ("events-injected", "injected")):
        with Session(engine) as session:
            run_pricing(session, demand_name, f"events-pricing-{suffix}", load_pricing_config())
            generate(
                session, f"events-pricing-{suffix}", f"events-quotations-{suffix}",
                date(2026, 3, 31), load_quotation_config(),
            )
            simulate_conversion(session, f"events-quotations-{suffix}", 42)
            generate_orders(
                session, f"events-quotations-{suffix}", f"events-orders-{suffix}", date(2026, 3, 31))
            session.commit()
    with Session(engine) as session:
        generate_demonstration_snapshot(
            session, config.name, "events-snapshot", date(2025, 12, 31), "normal")
        for suffix in ("baseline", "injected"):
            assess_credit(
                session, f"events-orders-{suffix}", "events-snapshot", f"events-credit-{suffix}",
                "balanced", date(2026, 3, 31),
            )
        session.commit()
    reference = {
        "database_path": database_path,
        "customers": customers,
        "products": products,
        "opening": opening,
        "opening_assets": opening_assets,
        "journal_count_before": journal_count_before,
        "journal_count_after_demand": journal_count_after_demand,
        "receivables": receivables_before,
    }
    engine.dispose()
    try:
        yield reference
    finally:
        sqlite_database_cleanup(database_path)


@pytest.fixture
def event_demo(
    event_demo_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup,
):
    database_path = tmp_path / "events.db"
    sqlite_database_copy(event_demo_reference["database_path"], database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield {**event_demo_reference, "engine": engine}
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


def test_event_config_validation_and_reproducible_independent_streams(event_demo):
    config = load_commercial_event_config()
    with pytest.raises(ValueError):
        InjectedCommercialEvent(
            event_id="bad-date", event_type="customer_loss", customer_code="CUS-001",
            effective_date=date(2026, 2, 2), end_date=date(2026, 2, 1), reason_code="bad",
        )
    with pytest.raises(ValueError):
        InjectedCommercialEvent(
            event_id="ambiguous-competition", event_type="competitive_pressure",
            customer_code="CUS-001", region="UK", effective_date=date(2026, 2, 1),
            reason_code="ambiguous",
        )
    with Session(event_demo["engine"]) as session:
        company = session.scalar(select(Company).where(Company.name == load_config().name))
        assert company is not None
        customers = session.execute(
            select(Customer, CustomerProfile).join(
                CustomerProfile, CustomerProfile.customer_id == Customer.id
            ).where(Customer.company_id == company.id)
        ).all()
        products = session.execute(
            select(Product, ProductProfile).join(
                ProductProfile, ProductProfile.product_id == Product.id
            ).where(ProductProfile.active.is_(True))
        ).all()
        # The independent event stream is deterministic and namespaced by purpose.
        assert event_random_stream(42, "same-run", "events").integers(0, 1000) == (
            event_random_stream(42, "same-run", "events").integers(0, 1000))
        assert event_random_stream(42, "same-run", "events").integers(0, 1000) != (
            event_random_stream(42, "same-run", "count").integers(0, 1000))
        assert config.maximum_events > 0
        generated = generate_stochastic_events(
            customers, products, date(2026, 1, 1), date(2026, 3, 31), 42, "reproducible", config)
        assert generated == generate_stochastic_events(
            customers, products, date(2026, 1, 1), date(2026, 3, 31), 42, "reproducible", config)
        cancellation_config = config.model_copy(update={
            "events_per_customer_month": Decimal("1"),
            "maximum_events": 50,
            "event_weights": {
                name: Decimal("1") if name == "contract_cancellation" else Decimal("0")
                for name in config.event_weights
            },
        })
        cancellation_events = generate_stochastic_events(
            customers, products, date(2026, 1, 1), date(2026, 3, 31),
            42, "cancellations", cancellation_config,
        )
        awards = {event.event_id: event for event in cancellation_events
                  if event.event_type == "major_contract_award"}
        cancellations = [event for event in cancellation_events
                         if event.event_type == "contract_cancellation"]
        assert cancellations
        assert all(event.parameters["contract_event_id"] in awards for event in cancellations)


def test_event_state_demand_contract_and_historical_as_of(event_demo):
    engine = event_demo["engine"]
    with Session(engine) as session:
        customer_id = event_demo["customers"]["CUS-002"]
        run = session.scalar(select(CommercialEvent).where(CommercialEvent.event_key == "contract-customer-3"))
        assert run is not None
        demand_run = session.scalar(select(OrderRun).where(OrderRun.name == "events-orders-injected"))
        assert demand_run is not None
        state_before = customer_state_at(
            session, demand_run.company_run_id, customer_id, date(2026, 1, 31))
        state_after = customer_state_at(
            session, demand_run.company_run_id, customer_id, date(2026, 2, 1))
        assert state_before["activity_status"] == "active"
        assert state_after["activity_status"] == "inactive"
        expansion_customer = event_demo["customers"]["CUS-001"]
        baseline_run_id = session.scalar(select(CompanySimulationRun.id).where(
            CompanySimulationRun.name == "events-baseline"))
        injected_run_id = session.scalar(select(CompanySimulationRun.id).where(
            CompanySimulationRun.name == "events-injected"))
        assert baseline_run_id is not None and injected_run_id is not None
        baseline_expansion_month = session.scalar(select(func.sum(ExpectedDemand.expected_quantity)).where(
            ExpectedDemand.run_id == baseline_run_id,
            ExpectedDemand.customer_id == expansion_customer,
            ExpectedDemand.month == date(2026, 1, 1),
        ))
        injected_expansion_month = session.scalar(select(func.sum(ExpectedDemand.expected_quantity)).where(
            ExpectedDemand.run_id == injected_run_id,
            ExpectedDemand.customer_id == expansion_customer,
            ExpectedDemand.month == date(2026, 1, 1),
        ))
        assert injected_expansion_month > baseline_expansion_month
        lost_customer = event_demo["customers"]["CUS-002"]
        february_demand = session.scalar(select(func.sum(ExpectedDemand.expected_quantity)).where(
            ExpectedDemand.run_id == injected_run_id,
            ExpectedDemand.customer_id == lost_customer,
            ExpectedDemand.month == date(2026, 2, 1),
        ))
        assert february_demand == 0
        acquired_customer = event_demo["customers"]["CUS-006"]
        march_demand = session.scalar(select(func.sum(ExpectedDemand.expected_quantity)).where(
            ExpectedDemand.run_id == injected_run_id,
            ExpectedDemand.customer_id == acquired_customer,
            ExpectedDemand.month == date(2026, 3, 1),
        ))
        assert march_demand > 0
        historical_events = event_rows(session, "events-injected", date(2026, 1, 31))
        assert "lose-customer-2" not in {item["event_id"] for item in historical_events["events"]}
        assert "insolvency-customer-4" not in {item["event_id"] for item in historical_events["events"]}
        contract = session.scalar(select(func.sum(ContractDemand.expected_quantity)).where(
            ContractDemand.event_id == run.id))
        assert contract is not None and contract > 0


def test_insolvency_restricts_credit_and_comparison_preserves_ledgers(event_demo):
    engine = event_demo["engine"]
    with Session(engine) as session:
        baseline_decisions = credit_summary(session, "events-credit-baseline", date(2026, 3, 31))
        event_decisions = credit_summary(session, "events-credit-injected", date(2026, 3, 31))
        insolvent_customer = event_demo["customers"]["CUS-004"]
        event_credit_run_id = session.scalar(select(CreditRun.id).where(
            CreditRun.name == "events-credit-injected"))
        insolvent_decisions = session.scalars(select(CreditDecision).where(
            CreditDecision.customer_id == insolvent_customer,
            CreditDecision.run_id == event_credit_run_id,
        )).all()
        assert event_decisions["decision_categories"]
        assert baseline_decisions["decision_categories"]
        assert all(decision.status == "rejected" for decision in insolvent_decisions)
        report = compare_event_scenarios(
            session, "events-baseline", "events-injected",
            "events-quotations-baseline", "events-quotations-injected",
            "events-orders-baseline", "events-orders-injected",
            "events-credit-baseline", "events-credit-injected", date(2026, 3, 31),
        )
        assert report["matched_economic_and_random_inputs"]
        assert report["paired_request_reference_count"] > 0
        assert "existing_commitments_affected_by_events" in report["event_scenario"]
        assert event_demo["journal_count_before"] == event_demo["journal_count_after_demand"]
        assert session.scalar(select(func.count(JournalEntry.id))) == event_demo["journal_count_before"]
        assert reconcile_opening(session, load_config().name)["reconciled"]
        company = session.scalar(select(Company).where(Company.name == load_config().name))
        assert company is not None
        opening = opening_balance_sheet(session, company.id)
        opening_assets = sum(
            (row.debit - row.credit for row in opening if row.classification == "asset"), Decimal(0))
        assert opening_assets == event_demo["opening_assets"]
        assert event_demo["opening_assets"] == Decimal("52000000.00")
        reservation_before = Decimal(event_decisions["active_credit_reservation_gbp"])
        approved_line = session.execute(
            select(SalesOrder, SalesOrderLine).join(
                SalesOrderLine, SalesOrderLine.order_id == SalesOrder.id
            ).join(
                CreditDecision, CreditDecision.order_id == SalesOrder.id
            ).where(
                CreditDecision.run_id == event_credit_run_id,
                CreditDecision.status == "approved",
                SalesOrderLine.ordered_quantity > 1,
            ).order_by(SalesOrder.created_date, SalesOrder.reference, SalesOrderLine.id).limit(1)
        ).first()
        assert approved_line is not None
        order, order_line = approved_line
        order_reference = order.reference
        order_sku = order_line.sku
        session.commit()
        cancel_order_line(
            session, "events-orders-injected", order_reference, order_sku,
            date(2026, 3, 31), 1, "commercial event reservation release test",
        )
        session.commit()
        reservation_after = Decimal(credit_summary(
            session, "events-credit-injected", date(2026, 3, 31)
        )["active_credit_reservation_gbp"])
        assert reservation_after < reservation_before
