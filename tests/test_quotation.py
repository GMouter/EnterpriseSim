import csv
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import PurchaseRequest
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_config import PricingConfig, load_pricing_config
from enterprisesim.commercial.pricing_models import PriceProposal
from enterprisesim.commercial.quotation import acceptance_probability, generate, simulate_conversion, transition
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.quotation_models import Quotation, QuotationEvent, QuotationOpportunity
from enterprisesim.commercial.quotation_reports import as_of, compare_strategies, export, summary
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.store import save_simulation
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture
def ready(
    quotation_reference, tmp_path, sqlite_database_copy, sqlite_database_cleanup,
):
    database_path = tmp_path / "quotation.db"
    sqlite_database_copy(quotation_reference, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        yield engine
    finally:
        engine.dispose()
        sqlite_database_cleanup(database_path)


@pytest.fixture(scope="module")
def quotation_reference(
    tmp_path_factory, seeded_database_template, sqlite_database_copy,
    sqlite_database_cleanup,
):
    database_path = tmp_path_factory.mktemp("quotation-reference") / "quotation.db"
    sqlite_database_copy(seeded_database_template, database_path)
    engine = make_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        with Session(engine) as session:
            seed_manufacturing(session, load_config(), load_manufacturing_config())
        with Session(engine) as session:
            activate(session, load_config().name)
        with Session(engine) as session:
            save_simulation(session, load_economic_config(), "baseline", "base", 42)
        with Session(engine) as session:
            simulate_demand(
                session, load_config().name, "base", "demand",
                date(2026, 1, 1), date(2026, 1, 31), 42, load_demand_config(),
            )
        for name, adjustment in (("normal", "0"), ("high", "0.15")):
            config_data = load_pricing_config().model_dump(mode="json")
            config_data["overrides"] = [{
                "sku": "*", "start": "2026-01-01", "end": "2026-12-31",
                "adjustment": adjustment,
            }]
            with Session(engine) as session:
                run_pricing(
                    session, "demand", name,
                    PricingConfig.model_validate(config_data),
                )
        for pricing, name in (("normal", "q-normal"), ("high", "q-high")):
            with Session(engine) as session:
                generate(
                    session, pricing, name, date(2026, 2, 28),
                    load_quotation_config(),
                )
    finally:
        engine.dispose()
    try:
        yield database_path
    finally:
        sqlite_database_cleanup(database_path)


def test_probability_and_benchmark_independence(ready):
    cfg = load_quotation_config()
    probs = [acceptance_probability(x, 1, 1, 0, 0, 30, cfg) for x in (0.8, 1, 1.2)]
    assert 0 < probs[2] < probs[1] < probs[0] < 1
    with Session(ready) as s:
        a = {x["request_reference"]: x for x in as_of(s, "q-normal", date(2026, 2, 28))["quotations"]}
        b = {x["request_reference"]: x for x in as_of(s, "q-high", date(2026, 2, 28))["quotations"]}
        assert a.keys() == b.keys()
        for key in a:
            assert a[key]["market_unit_gbp"] == b[key]["market_unit_gbp"]
            assert b[key]["acceptance_probability"] < a[key]["acceptance_probability"]


def test_lifecycle_asof_and_paired_draws(ready, tmp_path):
    for name in ("q-normal", "q-high"):
        with Session(ready) as s:
            simulate_conversion(s, name, 41)
    with Session(ready) as s:
        a = as_of(s, "q-normal", date(2026, 2, 28))
        b = as_of(s, "q-high", date(2026, 2, 28))
        assert len(a["quotations"]) > 0
        by_ref = {r["request_reference"]: r for r in b["quotations"]}
        for row in a["quotations"]:
            other = by_ref[row["request_reference"]]
            assert row["event_date"] == other["event_date"]
            if row["response_date"]:
                assert row["decision_draw"] == other["decision_draw"]
                assert row["issue_date"] <= row["response_date"] <= row["expiry_date"]
        event = s.scalar(select(QuotationEvent).where(QuotationEvent.status.in_(["accepted", "rejected"])))
        quote = s.get(Quotation, event.quotation_id)
        earlier = as_of(s, "q-normal" if quote.run_id == 1 else "q-high", quote.issue_date)
        row = next(r for r in earlier["quotations"] if r["quotation"] == quote.reference)
        if event.event_date > quote.issue_date:
            assert row["status"] == "open" and row["decision_draw"] is None
        with pytest.raises(ValueError, match="horizon"):
            as_of(s, "q-normal", date(2026, 3, 1))
        out = tmp_path / "quotes.csv"
        assert export(s, "q-normal", date(2026, 2, 28), out) == len(a["quotations"])
        with out.open(encoding="utf-8", newline="") as stream:
            assert len(list(csv.DictReader(stream))) == len(a["quotations"])
        cmp = compare_strategies(s, ["q-normal", "q-high"], 0, 30)
        assert cmp["strategies"]["q-high"]["mean_acceptance_probability"] < cmp["strategies"]["q-normal"]["mean_acceptance_probability"]
    with Session(ready) as s:
        with pytest.raises(ValueError, match="already simulated"):
            simulate_conversion(s, "q-normal", 41)


def test_transitions_duplicate_and_expiry(ready):
    with Session(ready) as s:
        quote = s.scalar(select(Quotation))
        with pytest.raises(ValueError, match="precedes"):
            transition(s, quote, "withdrawn", quote.issue_date - timedelta(days=1), "withdrawn")
        with pytest.raises(ValueError, match="after quotation expiry"):
            transition(s, quote, "accepted", quote.expiry_date + timedelta(days=1), "late")
        transition(s, quote, "withdrawn", quote.issue_date, "management")
        with pytest.raises(ValueError, match="already closed"):
            transition(s, quote, "accepted", quote.issue_date, "duplicate")
        s.rollback()
    with Session(ready) as s:
        with pytest.raises(ValueError, match="already exists"):
            generate(s, "normal", "q-normal", date(2026, 2, 28), load_quotation_config())


def test_missing_cost_unquoted_and_preservation(ready, tmp_path):
    data = load_pricing_config().model_dump(mode="json")
    data["default_policy"]["method"] = "target_margin"
    with Session(ready) as s:
        before = [(r.id, r.quantity, r.reference_value) for r in s.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
        proposals = [(p.id, p.result_json) for p in s.scalars(select(PriceProposal).order_by(PriceProposal.id))]
    with Session(ready) as s:
        run_pricing(s, "demand", "target", PricingConfig.model_validate(data))
    with Session(ready) as s:
        generate(s, "target", "q-target", date(2026, 2, 28), load_quotation_config())
    with Session(ready) as s:
        info = as_of(s, "q-target", date(2026, 2, 28))
        assert info["unquoted"] and all(item["reason"] == "unpriced_incomplete_non_manufactured" for item in info["unquoted"])
        out = tmp_path / "target.csv"
        assert export(s, "q-target", date(2026, 2, 28), out) == len(before)
        assert before == [(r.id, r.quantity, r.reference_value) for r in s.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
        current = [(p.id, p.result_json) for p in s.scalars(select(PriceProposal).order_by(PriceProposal.id))]
        assert current[:len(proposals)] == proposals
        company = s.scalar(select(Company))
        assert sum(r.debit for r in opening_balance_sheet(s, company.id) if r.classification == "asset") == Decimal("52000000")
        assert len(s.scalars(select(JournalEntry)).all()) == 1


def test_changed_pricing_proposals_are_rejected(ready):
    with Session(ready) as s:
        p = s.scalar(select(PriceProposal).where(PriceProposal.pricing_run_id == 1))
        row = json.loads(p.result_json)
        row["transaction_unit"] = "1.00"
        p.result_json = json.dumps(row)
        s.commit()
        with pytest.raises(ValueError, match="fingerprint"):
            summary(s, "q-normal", date(2026, 2, 28))


def test_expiry_and_horizon_boundary(ready):
    data = load_quotation_config().model_dump()
    data["validity_days"] = 2
    data["response_days_by_size"] = {"small": [10], "medium": [10], "large": [10]}
    cfg = load_quotation_config().model_validate(data)
    with Session(ready) as s:
        generate(s, "normal", "expiry", date(2026, 1, 31), cfg)
    with Session(ready) as s:
        simulate_conversion(s, "expiry", 7)
    with Session(ready) as s:
        report = as_of(s, "expiry", date(2026, 1, 31))
        statuses = {row["status"] for row in report["quotations"]}
        assert statuses == {"open", "expired"}
        assert all(row["event_date"] is None or
                   date.fromisoformat(row["event_date"]) == date.fromisoformat(row["expiry_date"]) + timedelta(days=1)
                   for row in report["quotations"])
