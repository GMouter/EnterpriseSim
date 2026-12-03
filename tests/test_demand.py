import csv
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand import (economic_path, expected_quantity, reference_profiles, reference_summary,
                                              requests_for, simulate_demand)
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import CompanySimulationRun, ExpectedDemand, PurchaseRequest
from enterprisesim.commercial.demand_reports import checked_run, export_requests, summary
from enterprisesim.config import load_config
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.models import EconomicObservation
from enterprisesim.economics.store import save_simulation
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture
def ready(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    with Session(seeded) as session:
        activate(session, load_config().name)
    with Session(seeded) as session:
        save_simulation(session, load_economic_config(), "baseline", "econ", 42)
    return seeded


def test_reference_margins_preferences_and_neutral(ready):
    with Session(ready) as session:
        cfg = load_demand_config()
        profiles = reference_profiles(session, load_config().name, cfg)
        report = reference_summary(profiles)
        assert len(profiles) == 3750
        assert report["total_gbp"] == pytest.approx(80000000, abs=.01)
        assert report["region_gbp"] == pytest.approx({"UK": 36000000, "Europe": 28000000, "North America": 16000000}, abs=.01)
        assert report["division_gbp"] == pytest.approx({"Industrial pumps": 24000000, "Hydraulic systems": 18000000,
                "Precision components": 16000000, "Industrial control systems": 14000000,
                "Spare parts and servicing": 8000000}, abs=.01)
        first = profiles[0]
        assert sum(expected_quantity(first, date(2026, m, 1), 100, cfg) for m in range(1, 13)) == pytest.approx(first.annual_value / float(first.price))
        uneven = cfg.model_copy(update={"seasonality": {"uniform": list(range(1, 13))}})
        assert sum(expected_quantity(first, date(2026, m, 1), 100, uneven) for m in range(1, 13)) == pytest.approx(first.annual_value / float(first.price))
        assert expected_quantity(first, date(2026, 12, 1), 100, uneven) == pytest.approx(12 * expected_quantity(first, date(2026, 1, 1), 100, uneven))
        assert expected_quantity(first, date(2026, 1, 1), 80, cfg) == pytest.approx(.8 * expected_quantity(first, date(2026, 1, 1), 100, cfg))
        customer = session.get(CustomerProfile, first.customer_id)
        values = [p for p in profiles if p.customer_id == customer.customer_id]
        preferred = sum(p.annual_value for p in values if p.division == customer.preference)
        modified = cfg.model_copy(update={"preference_multiplier": 1.0})
        neutral = reference_profiles(session, load_config().name, modified)
        assert preferred > sum(p.annual_value for p in neutral if p.customer_id == customer.customer_id and p.division == customer.preference)


def test_invalid_config_and_exposure(ready):
    data = load_demand_config().model_dump()
    data["seasonality"]["uniform"] = [0] * 12
    with pytest.raises(ValidationError):
        load_demand_config().model_validate(data)
    with Session(ready) as session:
        product = session.scalar(select(ProductProfile))
        product.regional_exposure = "UK 100%; Europe 0%; North America 0%"
        session.flush()
        with pytest.raises(ValueError, match="regional target"):
            reference_profiles(session, load_config().name, load_demand_config())


def test_request_reproducibility_and_common_random_numbers(ready):
    with Session(ready) as session:
        row = reference_profiles(session, load_config().name, load_demand_config())[0]
        cfg = load_demand_config()
        when = date(2026, 1, 1)
        left = requests_for(row, when, 50, 123, cfg)
        right = requests_for(row, when, 100, 123, cfg)
        assert left == requests_for(row, when, 50, 123, cfg)
        assert left == right[:len(left)]
        assert all(q > 0 and when <= d <= date(2026, 1, 31) for d, q in right)
        assert left != requests_for(row, when, 50, 124, cfg)
        realised = [sum(q for _, q in requests_for(row, when, 50, seed, cfg)) for seed in range(1200)]
        assert sum(realised) / len(realised) == pytest.approx(50, abs=2.5)


def test_run_isolation_export_and_ledger(ready, tmp_path):
    cfg = load_demand_config()
    for name in ("one", "two"):
        with Session(ready) as session:
            simulate_demand(session, load_config().name, "econ", name, date(2026, 1, 1), date(2026, 1, 31), 9, cfg)
    with Session(ready) as session:
        one = checked_run(session, "one")
        two = checked_run(session, "two")
        assert one.id != two.id
        query = lambda run: [(r.reference, r.quantity, r.request_date, r.reference_value) for r in
                             session.scalars(select(PurchaseRequest).where(PurchaseRequest.run_id == run.id).order_by(PurchaseRequest.reference))]
        assert query(one) == query(two)
        count = len(query(one))
        assert count > 0
        assert len(session.scalars(select(ExpectedDemand).where(ExpectedDemand.run_id == one.id)).all()) == 3750
        for dimension in ("product", "division", "customer", "region", "facility"):
            result = summary(session, "one", dimension)
            assert sum(r["request_count"] for r in result) == count
        output = tmp_path / "requests.csv"
        assert export_requests(session, "one", output) == count
        with output.open(newline="", encoding="utf-8") as file:
            exported = list(csv.DictReader(file))
        assert len(exported) == count and all(r["run"] == "one" for r in exported)
        assert sum(Decimal(r["reference_value_gbp"]) for r in exported) == sum(r[3] for r in query(one))
        company = session.scalar(select(Company))
        rows = opening_balance_sheet(session, company.id)
        assert sum(r.debit for r in rows if r.classification == "asset") == Decimal("52000000")
        assert len(session.scalars(select(JournalEntry)).all()) == 1
    with Session(ready) as session:
        with pytest.raises(ValueError, match="already exists"):
            simulate_demand(session, load_config().name, "econ", "one", date(2026, 1, 1), date(2026, 1, 31), 9, cfg)
    with Session(ready) as session:
        assert len(session.scalars(select(CompanySimulationRun)).all()) == 2


def test_no_lookahead_and_coverage(ready):
    with Session(ready) as session:
        obs = session.scalar(select(EconomicObservation).where(EconomicObservation.month == date(2026, 1, 1),
                                                                EconomicObservation.variable_code == "uk_demand_index"))
        obs.release_date = date(2026, 1, 2)
        session.commit()
        with pytest.raises(ValueError, match="unavailable"):
            economic_path(session, "econ", [date(2026, 1, 1)])
    with Session(ready) as session:
        with pytest.raises(ValueError, match="complete months"):
            simulate_demand(session, load_config().name, "econ", "bad", date(2026, 1, 2), date(2026, 1, 31), 1, load_demand_config())
        with pytest.raises(ValueError, match="missing"):
            economic_path(session, "econ", [date(2031, 1, 1)])


def test_changed_customer_fingerprint_rejected(ready):
    with Session(ready) as session:
        simulate_demand(session, load_config().name, "econ", "fingerprint", date(2026, 1, 1), date(2026, 1, 31), 1, load_demand_config())
    with Session(ready) as session:
        customer = session.scalar(select(CustomerProfile))
        customer.economic_sensitivity += Decimal(".1")
        session.commit()
        with pytest.raises(ValueError, match="customer master fingerprint"):
            checked_run(session, "fingerprint")


def test_changed_economic_fingerprint_rejected(ready):
    with Session(ready) as session:
        simulate_demand(session, load_config().name, "econ", "economic-hash", date(2026, 1, 1), date(2026, 1, 31), 1, load_demand_config())
    with Session(ready) as session:
        obs = session.scalar(select(EconomicObservation).where(EconomicObservation.month == date(2026, 1, 1),
                                                                EconomicObservation.variable_code == "uk_demand_index"))
        obs.value += 1
        session.commit()
        with pytest.raises(ValueError, match="economic run fingerprint"):
            checked_run(session, "economic-hash")
