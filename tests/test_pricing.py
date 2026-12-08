import csv
import json
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.cli import main
from enterprisesim.commercial.demand import simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import PurchaseRequest
from enterprisesim.commercial.pricing import ObservationIndex, calculate_price, observation, run_pricing
from enterprisesim.commercial.pricing_config import PricingConfig, load_pricing_config
from enterprisesim.commercial.pricing_reports import export, report, results, sensitivity
from enterprisesim.config import load_config
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.models import EconomicObservation
from enterprisesim.economics.store import save_simulation
from enterprisesim.manufacturing.active import activate
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, Customer, JournalEntry
from enterprisesim.reports import opening_balance_sheet

D = Decimal


@pytest.fixture
def ready(seeded):
    with Session(seeded) as s:
        seed_manufacturing(s, load_config(), load_manufacturing_config())
    with Session(seeded) as s:
        activate(s, load_config().name)
    with Session(seeded) as s:
        save_simulation(s, load_economic_config(), "baseline", "base", 42)
    with Session(seeded) as s:
        save_simulation(s, load_economic_config(), "severe_recession", "recession", 42)
    with Session(seeded) as s:
        simulate_demand(s, load_config().name, "base", "demand", date(2026, 1, 1), date(2026, 1, 31), 42, load_demand_config())
    return seeded


def input_case():
    request = PurchaseRequest(reference="R1", request_date=date(2026, 1, 20), quantity=10, reference_price=D("100.00"))
    profile = ProductProfile(sku="SKU-001", product_type="manufactured")
    customer = Customer(currency_code="EUR")
    customer_profile = CustomerProfile(code="CUS-001", region="Europe")
    components = {"raw_materials": D("20"), "purchased_components": D("10"), "outsourced_processing": D("10"),
                  "direct_production_labour": D("10"), "variable_machine_operating_cost": D("10"),
                  "fixed_manufacturing_overhead": D("10"), "manufacturing_depreciation": D("10")}
    values = {"steel_index": 110, "electronics_index": 120, "electricity_index": 130,
              "freight_index": 110, "gbp_eur": 1.2}
    obs = [EconomicObservation(variable_code=k, value=v, month=date(2026, 1, 1), observation_date=date(2026, 1, 1),
                               release_date=None) for k, v in values.items()]
    return request, profile, customer, customer_profile, {"components_gbp": components}, obs


def with_method(method):
    data = load_pricing_config().model_dump()
    data["default_policy"]["method"] = method
    return PricingConfig.model_validate(data)


def test_cost_methods_and_fx():
    args = input_case()
    ref = calculate_price(*args, False, with_method("reference"))
    assert ref["transaction_unit"] == "120.00" and ref["gbp_equivalent_unit"] == "100.00"
    assert ref["adjusted_standard_cost_gbp"] == "88.00"
    market = calculate_price(*args, False, with_method("market"))
    assert market["net_gbp_before_fx"] == "110.00"
    plus = calculate_price(*args, False, with_method("cost_plus"))
    assert plus["net_gbp_before_fx"] == "105.60"
    partial = calculate_price(*args, False, with_method("pass_through"))
    assert partial["net_gbp_before_fx"] == "104.00"
    target = calculate_price(*args, False, with_method("target_margin"))
    assert target["net_gbp_before_fx"] == "129.41"


def test_precedence_discounts_margin_and_local_currency():
    args = input_case()
    data = load_pricing_config().model_dump(mode="json")
    data["product_policies"]["SKU-001"] = {**data["default_policy"], "method": "market", "minimum_margin": "0.5"}
    data["region_adjustments"]["Europe"] = "0.10"
    data["customer_discounts"] = {"CUS-001": "0.05"}
    data["volume_bands"] = [{"minimum_quantity": 10, "discount": "0.05"}]
    data["overrides"] = [{"sku": "*", "start": "2026-01-01", "end": "2026-12-31", "adjustment": "0.10"},
                         {"sku": "SKU-001", "start": "2026-01-01", "end": "2026-12-31", "adjustment": "0.05"}]
    data["local_reference_prices"] = {"SKU-001": {"EUR": "150.00"}}
    result = calculate_price(*args, False, PricingConfig.model_validate(data))
    assert result["policy"] == "market" and result["management_adjustment_gbp"] == "5.50"
    assert result["gross_list_gbp"] == "127.05"
    assert result["net_gbp_before_fx"] == "114.35"
    assert result["transaction_unit"] == "171.53"
    assert result["pricing_basis"] == "fixed_local_reference"
    assert result["margin_status"] == "below_minimum"
    data["customer_discounts"]["CUS-001"] = "0.19"
    with pytest.raises(ValueError, match="combined discount"):
        calculate_price(*args, False, PricingConfig.model_validate(data))
    data["overrides"].append(data["overrides"][-1])
    with pytest.raises(ValidationError, match="overlapping"):
        PricingConfig.model_validate(data)


def test_missing_fx_and_lookahead():
    args = input_case()
    with pytest.raises(ValueError, match="gbp_eur"):
        calculate_price(*args[:-1], [o for o in args[-1] if o.variable_code != "gbp_eur"], False, load_pricing_config())
    for row in args[-1]:
        row.release_date = date(2026, 1, 21)
    with pytest.raises(ValueError, match="point-in-time"):
        calculate_price(*args, True, load_pricing_config())


def test_observation_index_preserves_temporal_selection_and_run_isolation():
    def row(value, month, observed, released):
        return EconomicObservation(variable_code="steel_index", value=value, month=month,
                                   observation_date=observed, release_date=released)

    jan = date(2026, 1, 1)
    feb = date(2026, 2, 1)
    observations = [
        row(100, jan, jan, jan),
        row(101, jan, jan, jan),
        row(110, feb, feb, date(2026, 2, 10)),
        row(120, feb, date(2026, 2, 5), None),
        row(float("nan"), date(2026, 3, 1), date(2026, 3, 1), date(2026, 3, 1)),
    ]
    index = ObservationIndex(observations)
    other = ObservationIndex([row(200, jan, jan, jan)])
    for when in (jan, feb, date(2026, 2, 7), date(2026, 2, 10)):
        for historical in (True, False):
            assert observation(index, "steel_index", when, historical) is observation(
                observations, "steel_index", when, historical)
    assert observation(index, "steel_index", jan, True) is observations[0]
    assert observation(index, "steel_index", date(2026, 2, 7), True) is observations[0]
    assert observation(index, "steel_index", date(2026, 2, 7), False) is observations[3]
    assert observation(other, "steel_index", jan, True).value == 200
    with pytest.raises(ValueError, match="missing point-in-time"):
        observation(index, "steel_index", date(2025, 12, 31), True)
    with pytest.raises(ValueError, match="invalid positive"):
        observation(index, "steel_index", date(2026, 3, 1), True)


def test_usd_gbp_and_annual_rate_not_monthly_inflation():
    request, product, customer, profile, standard, obs = input_case()
    obs.append(EconomicObservation(variable_code="uk_wage_inflation", value=50, month=date(2026, 1, 1),
                                   observation_date=date(2026, 1, 1)))
    obs.append(EconomicObservation(variable_code="gbp_usd", value=1.25, month=date(2026, 1, 1),
                                   observation_date=date(2026, 1, 1)))
    customer.currency_code = "USD"
    result = calculate_price(request, product, customer, profile, standard, obs, False, with_method("reference"))
    assert result["transaction_unit"] == "125.00"
    assert result["adjusted_standard_cost_gbp"] == "88.00"
    customer.currency_code = "GBP"
    result = calculate_price(request, product, customer, profile, standard, obs, False, with_method("reference"))
    assert result["transaction_total"] == "1000.00"


def test_incomplete_costs_are_explicit():
    request, product, customer, profile, _, obs = input_case()
    result = calculate_price(request, product, customer, profile, None, obs, False, with_method("target_margin"))
    assert result["net_gbp_before_fx"] is None
    assert result["cost_status"] == "incomplete_non_manufactured"
    assert result["margin_status"] == "unavailable"


def test_run_reproducibility_isolation_and_ledger(ready, tmp_path):
    with Session(ready) as s:
        before = [(r.id, r.reference, r.quantity, r.reference_price, r.reference_value) for r in
                  s.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
    for name in ("price1", "price2"):
        with Session(ready) as s:
            run_pricing(s, "demand", name, load_pricing_config())
    with Session(ready) as s:
        _, a = results(s, "price1")
        _, b = results(s, "price2")
        assert a == b
        after = [(r.id, r.reference, r.quantity, r.reference_price, r.reference_value) for r in
                 s.scalars(select(PurchaseRequest).order_by(PurchaseRequest.id))]
        assert before == after
        assert len(a) == len(s.scalars(select(PurchaseRequest)).all())
        assert report(s, "price1")[0]["priced_requests"] == len(a)
        path = tmp_path / "out.csv"
        assert export(s, "price1", path) == len(a)
        with path.open(encoding="utf-8", newline="") as file:
            assert len(list(csv.DictReader(file))) == len(a)
        company = s.scalar(select(Company))
        assert sum(r.debit for r in opening_balance_sheet(s, company.id) if r.classification == "asset") == D("52000000")
        assert len(s.scalars(select(JournalEntry)).all()) == 1
        result = sensitivity(s, company.name, "base", "recession", date(2026, 1, 1))
        assert result["controlled"]["80"]["total_gbp"] == pytest.approx(64000000)
        assert result["combined_sensitivity"]["min"] == result["combined_sensitivity"]["max"] == 1
    with Session(ready) as s:
        req = s.scalar(select(PurchaseRequest))
        req.quantity += 1
        s.commit()
        with pytest.raises(ValueError, match="fingerprint"):
            results(s, "price1")


def test_cli_pricing_validation_and_reporting(ready, db_url, capsys, tmp_path):
    args = ["--database-url", db_url]
    assert main(args + ["validate-pricing"]) == 0
    assert main(args + ["price-demand", "--demand-run", "demand", "--run", "cli-price"]) == 0
    assert main(args + ["pricing-summary", "--run", "cli-price", "--by", "currency"]) == 0
    assert "priced_requests" in capsys.readouterr().out
    assert main(args + ["export-pricing", "--run", "cli-price", "--output", str(tmp_path / "out.csv")]) == 0
