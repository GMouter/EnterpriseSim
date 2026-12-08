"""Deterministic indicative pricing of existing purchase requests."""

import json
import math
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import PurchaseRequest
from enterprisesim.commercial.demand_reports import checked_run
from enterprisesim.commercial.pricing_config import PricingConfig, config_json
from enterprisesim.commercial.pricing_models import PriceProposal, PricingRun
from enterprisesim.economics.models import EconomicObservation, EconomicRun
from enterprisesim.manufacturing.active import digest
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.manufacturing.standard_cost import StandardCostCalculator
from enterprisesim.models import Company, Customer

D = Decimal
CENT = D(".01")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def capture_inputs(session: Session, demand_name: str):
    demand = checked_run(session, demand_name)
    economic = session.get(EconomicRun, demand.economic_run_id)
    company = session.get(Company, demand.company_id)
    calculator = StandardCostCalculator(session, company.name)
    if calculator.revision.id != demand.manufacturing_revision_id:
        raise ValueError("active manufacturing revision differs from demand run")
    requests = session.scalars(select(PurchaseRequest).where(PurchaseRequest.run_id == demand.id)
                               .order_by(PurchaseRequest.reference)).all()
    if not requests:
        raise ValueError("demand run has no purchase requests")
    observations = session.scalars(select(EconomicObservation).where(
        EconomicObservation.run_id == economic.id, EconomicObservation.month <= demand.end_date)
        .order_by(EconomicObservation.variable_code, EconomicObservation.month)).all()
    serial = {
        "demand": [demand.name, demand.configuration_hash, demand.master_hash, demand.economic_hash,
                   demand.manufacturing_hash, demand.start_date.isoformat(), demand.end_date.isoformat(), demand.seed],
        "requests": [{col.name: str(getattr(req, col.name)) for col in req.__table__.columns} for req in requests],
        "economic": [{col.name: str(getattr(obs, col.name)) for col in obs.__table__.columns} for obs in observations],
        "economic_run": [economic.name, economic.mode, economic.config_json, economic.seed],
    }
    return demand, economic, calculator, requests, observations, digest(json.dumps(serial, sort_keys=True))


class ObservationIndex:
    """Run-local ordering of observations; equal keys retain input precedence."""

    def __init__(self, observations: list[EconomicObservation]):
        groups: dict[str, list[EconomicObservation]] = defaultdict(list)
        for item in observations:
            groups[item.variable_code].append(item)
        self.by_variable = {
            code: sorted(rows, key=lambda x: (x.month, x.observation_date, x.release_date or x.observation_date),
                         reverse=True)
            for code, rows in groups.items()
        }


def observation(observations: list[EconomicObservation] | ObservationIndex, code: str,
                when: date, historical: bool) -> EconomicObservation:
    if isinstance(observations, ObservationIndex):
        candidates = observations.by_variable.get(code, ())
    else:
        candidates = sorted((o for o in observations if o.variable_code == code),
                            key=lambda x: (x.month, x.observation_date, x.release_date or x.observation_date),
                            reverse=True)
    item = next((o for o in candidates if o.month <= when and o.observation_date <= when
                 and (o.release_date is not None and o.release_date <= when or o.release_date is None and not historical)),
                None)
    if item is None:
        raise ValueError(f"missing point-in-time economic observation {code} at {when}")
    if not math.isfinite(item.value) or item.value <= 0:
        raise ValueError(f"invalid positive economic index or FX rate: {code}")
    return item


def calculate_price(request: PurchaseRequest, profile: ProductProfile, customer: Customer,
                    customer_profile: CustomerProfile, standard: dict | None,
                    observations: list[EconomicObservation] | ObservationIndex, historical: bool, config: PricingConfig) -> dict:
    policy = config.product_policies.get(profile.sku, config.default_policy)
    when = request.request_date
    needed = {config.market_index, "steel_index", "electronics_index", "electricity_index"}
    if customer.currency_code != "GBP":
        if customer.currency_code not in {"EUR", "USD"}:
            raise ValueError(f"unsupported transaction currency {customer.currency_code}")
        needed.add("gbp_eur" if customer.currency_code == "EUR" else "gbp_usd")
    values = {code: observation(observations, code, when, historical) for code in needed}
    market = D(str(values[config.market_index].value)) / 100
    adjusted = None
    base_cost = None
    parts = None
    if standard is not None:
        components = standard["components_gbp"]
        factors = {"raw_materials": D(str(values["steel_index"].value)) / 100,
                   "purchased_components": D(str(values["electronics_index"].value)) / 100,
                   "outsourced_processing": D(str(values["steel_index"].value)) / 100,
                   "variable_machine_operating_cost": D(str(values["electricity_index"].value)) / 100,
                   "direct_production_labour": D(1), "fixed_manufacturing_overhead": D(1),
                   "manufacturing_depreciation": D(1)}
        if not set(components) <= set(factors):
            raise ValueError("standard-cost component structure changed")
        base_cost = sum(components.values(), D(0))
        parts = {key: components.get(key, D(0)) * factor for key, factor in factors.items()}
        adjusted = sum(parts.values(), D(0))
    ref = request.reference_price
    market_adjustment = ref * (market - 1) if policy.method == "market" else D(0)
    cost_adjustment = D(0)
    if policy.method == "reference":
        base = ref
    elif policy.method == "market":
        base = ref + market_adjustment
    elif adjusted is None:
        base = None
    elif policy.method == "cost_plus":
        base = adjusted * (1 + policy.markup)
        cost_adjustment = base - ref
    elif policy.method == "pass_through":
        cost_adjustment = (adjusted - base_cost) * policy.pass_through
        base = ref + cost_adjustment
    else:
        base = adjusted / (1 - policy.target_margin)
        cost_adjustment = base - ref
    applicable = [o for o in config.overrides if o.sku in {profile.sku, "*"} and o.start <= when <= o.end]
    override = next((o for o in applicable if o.sku == profile.sku), None)
    if override is None:
        override = next((o for o in applicable if o.sku == "*"), None)
    management_adjustment = None if base is None else base * (override.adjustment if override else D(0))
    regional_adjustment = None if base is None else (base + management_adjustment) * config.region_adjustments[customer_profile.region]
    listing = None if base is None else money(base + management_adjustment + regional_adjustment)
    customer_discount = config.customer_discounts.get(customer_profile.code, D(0))
    volume_discount = max((band.discount for band in config.volume_bands if request.quantity >= band.minimum_quantity), default=D(0))
    if customer_discount + volume_discount > config.maximum_discount:
        raise ValueError(f"combined discount exceeds maximum for {request.reference}")
    if listing is not None and listing <= 0:
        raise ValueError(f"nonpositive proposed list price for {request.reference}")
    net_gbp = None if listing is None else money(listing * (1 - customer_discount - volume_discount))
    if net_gbp is not None and net_gbp <= 0:
        raise ValueError(f"nonpositive proposed net price for {request.reference}")
    fx = D(1)
    fx_date = when
    if customer.currency_code != "GBP":
        fx_obs = values["gbp_eur" if customer.currency_code == "EUR" else "gbp_usd"]
        fx = D(str(fx_obs.value))
        fx_date = fx_obs.observation_date
    local_ref = config.local_reference_prices.get(profile.sku, {}).get(customer.currency_code)
    if local_ref is not None:
        if net_gbp is None:
            transaction = None
        else:
            transaction = money(local_ref * net_gbp / ref)
        pricing_basis = "fixed_local_reference"
    else:
        transaction = None if net_gbp is None else money(net_gbp * fx)
        pricing_basis = "gbp_converted"
    if transaction is not None and transaction <= 0:
        raise ValueError("transaction currency price rounds to zero")
    gbp_unit = None if transaction is None else money(transaction / fx)
    margin = None if gbp_unit is None or adjusted is None else (gbp_unit - adjusted) / gbp_unit
    return {
        "request": request.reference, "sku": profile.sku, "customer": customer_profile.code,
        "region": customer_profile.region, "quantity": request.quantity, "pricing_date": when.isoformat(),
        "policy": policy.method, "currency": customer.currency_code, "pricing_basis": pricing_basis,
        "reference_unit_gbp": str(ref), "market_inflation_adjustment_gbp": str(money(market_adjustment)),
        "cost_adjustment_gbp": str(money(cost_adjustment)),
        "management_adjustment_gbp": None if management_adjustment is None else str(money(management_adjustment)),
        "regional_adjustment_gbp": None if regional_adjustment is None else str(money(regional_adjustment)),
        "gross_list_gbp": None if listing is None else str(listing),
        "customer_discount": str(customer_discount), "volume_discount": str(volume_discount),
        "net_gbp_before_fx": None if net_gbp is None else str(net_gbp),
        "transaction_unit": None if transaction is None else str(transaction),
        "transaction_total": None if transaction is None else str(transaction * request.quantity),
        "fx_rate_quote_per_gbp": str(fx), "fx_observation_date": fx_date.isoformat(),
        "gbp_equivalent_unit": None if gbp_unit is None else str(gbp_unit),
        "indicative_gbp_total": None if transaction is None else str(money(transaction * request.quantity / fx)),
        "reference_standard_cost_gbp": None if base_cost is None else str(money(base_cost)),
        "adjusted_standard_cost_gbp": None if adjusted is None else str(money(adjusted)),
        "adjusted_cost_components_gbp": None if parts is None else {k: str(money(v)) for k, v in parts.items()},
        "standard_cost_margin": None if margin is None else str(margin),
        "margin_status": "unavailable" if margin is None else "below_minimum" if margin < policy.minimum_margin else "compliant",
        "cost_status": "incomplete_non_manufactured" if adjusted is None else "synthetic_partial_indexation",
        "economic_inputs": {k: {"value": str(v.value), "observation_date": v.observation_date.isoformat(),
                                "release_date": v.release_date.isoformat() if v.release_date else None}
                            for k, v in values.items()},
    }


def run_pricing(session: Session, demand_name: str, name: str, config: PricingConfig) -> int:
    if not name.strip() or len(name) > 100:
        raise ValueError("invalid pricing run name")
    with session.begin():
        demand, economic, calculator, requests, observations, input_hash = capture_inputs(session, demand_name)
        observation_index = ObservationIndex(observations)
        skus = set(session.scalars(select(ProductProfile.sku)))
        customers = set(session.scalars(select(CustomerProfile.code)))
        unknown = (set(config.product_policies) | set(config.local_reference_prices) | {o.sku for o in config.overrides if o.sku != "*"}) - skus
        if unknown or set(config.customer_discounts) - customers:
            raise ValueError(f"unknown product or customer identifiers in pricing configuration: {sorted(unknown)}")
        if session.scalar(select(PricingRun.id).where(PricingRun.name == name)) is not None:
            raise ValueError("pricing run name already exists")
        content = config_json(config)
        db_run = PricingRun(name=name, demand_run_id=demand.id, version=config.version, config_hash=digest(content),
                            config_json=content, input_hash=input_hash, status="completed")
        session.add(db_run)
        session.flush()
        run_id = db_run.id
        standards = {}
        for request in requests:
            profile = session.get(ProductProfile, request.product_id)
            customer = session.get(Customer, request.customer_id)
            customer_profile = session.get(CustomerProfile, request.customer_id)
            if profile.sku not in standards:
                standards[profile.sku] = calculator.calculate(profile.sku) if profile.product_type == "manufactured" else None
            result = calculate_price(request, profile, customer, customer_profile, standards[profile.sku], observation_index,
                                     economic.mode == "historical", config)
            session.add(PriceProposal(pricing_run_id=run_id, request_id=request.id,
                                      result_json=json.dumps(result, sort_keys=True, separators=(",", ":"))))
        return run_id
