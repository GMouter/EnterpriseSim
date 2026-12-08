"""Quotation creation, conversion and auditable terminal transitions."""

import hashlib
import json
import math
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.events import customer_state_at
from enterprisesim.commercial.pricing import ObservationIndex, capture_inputs, observation
from enterprisesim.commercial.pricing_models import PriceProposal, PricingRun
from enterprisesim.commercial.pricing_reports import results as pricing_results
from enterprisesim.commercial.quotation_config import QuotationConfig, canonical_config
from enterprisesim.commercial.quotation_models import Quotation, QuotationEvent, QuotationOpportunity, QuotationRun
from enterprisesim.manufacturing.active import digest
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile


def pricing_fingerprint(session: Session, name: str):
    pricing, _ = pricing_results(session, name)
    demand = session.get(CompanySimulationRun, pricing.demand_run_id)
    _, economic, _, requests, observations, _ = capture_inputs(session, demand.name)
    proposals = session.scalars(select(PriceProposal).where(PriceProposal.pricing_run_id == pricing.id)
                                .order_by(PriceProposal.request_id)).all()
    request_ids = {r.id for r in requests}
    if {p.request_id for p in proposals} != request_ids or len(proposals) != len(requests):
        raise ValueError("pricing proposals do not match complete demand population")
    content = [[p.id, p.request_id, p.result_json] for p in proposals]
    return pricing, demand, economic, requests, observations, proposals, digest(json.dumps(
        {"version": pricing.version, "hash": pricing.config_hash, "inputs": pricing.input_hash,
         "proposals": content}, sort_keys=True))


def acceptance_probability(relative_price: float, customer_sensitivity: float, product_sensitivity: float,
                           relationship: float, propensity: float, lead_days: int, config: QuotationConfig) -> float:
    if relative_price <= 0 or customer_sensitivity < 0 or product_sensitivity < 0:
        raise ValueError("invalid relative price or sensitivity")
    disadvantage = max(0, lead_days - config.competitor_lead_days) / config.competitor_lead_days
    logit = (config.intercept + propensity + relationship
             - config.price_coefficient * customer_sensitivity * product_sensitivity * math.log(relative_price)
             - config.lead_time_coefficient * disadvantage)
    return 1 / (1 + math.exp(-logit)) if logit >= 0 else math.exp(logit) / (1 + math.exp(logit))


def decision_rng(seed: int, reference: str, purpose: str) -> np.random.Generator:
    key = f"quotation-v1|{seed}|{reference}|{purpose}".encode("utf-8")
    return np.random.default_rng(int.from_bytes(hashlib.sha256(key).digest()[:16], "big"))


def generate(session: Session, pricing_name: str, run_name: str, horizon: date, config: QuotationConfig) -> int:
    if not run_name.strip() or len(run_name) > 100:
        raise ValueError("invalid quotation run name")
    with session.begin():
        pricing, demand, economic, requests, observations, proposals, fingerprint = pricing_fingerprint(session, pricing_name)
        if horizon < demand.end_date:
            raise ValueError("quotation horizon must include the complete request dataset")
        if session.scalar(select(QuotationRun.id).where(QuotationRun.name == run_name)) is not None:
            raise ValueError("quotation run name already exists")
        customers = {c.customer_id: c for c in session.scalars(select(CustomerProfile))}
        products = {p.product_id: p for p in session.scalars(select(ProductProfile))}
        unknown = set(config.propensity_by_customer) - {c.code for c in customers.values()}
        if unknown:
            raise ValueError(f"unknown customer propensity keys: {sorted(unknown)}")
        content = canonical_config(config)
        run = QuotationRun(name=run_name, pricing_run_id=pricing.id, company_run_id=demand.id,
                           config_version=config.version, config_hash=digest(content), config_json=content,
                           pricing_hash=fingerprint, horizon=horizon, state="generated", seed=None)
        session.add(run)
        session.flush()
        request_map = {r.id: r for r in requests}
        observation_index = ObservationIndex(observations)
        states: dict[tuple[int, date], dict] = {}
        for proposal in proposals:
            request = request_map[proposal.request_id]
            row = json.loads(proposal.result_json)
            if row["request"] != request.reference or row["quantity"] != request.quantity:
                raise ValueError("pricing proposal does not match request")
            if row["transaction_unit"] is None:
                session.add(QuotationOpportunity(run_id=run.id, proposal_id=proposal.id, request_id=request.id,
                                                 reason="unpriced_" + row["cost_status"]))
                continue
            customer = customers[request.customer_id]
            product = products[request.product_id]
            if float(customer.price_sensitivity) < 0 or float(product.pricing_sensitivity) < 0:
                raise ValueError("negative price sensitivity")
            if customer.size not in config.relationship_by_size or customer.region not in config.market_region_factor:
                raise ValueError("customer size or region is not covered by quotation configuration")
            market_obs = observation(observation_index, config.market_index, request.request_date, economic.mode == "historical")
            market_gbp = (request.reference_price * Decimal(str(market_obs.value)) / 100 *
                          Decimal(str(config.market_region_factor[customer.region])))
            if market_gbp <= 0:
                raise ValueError("invalid market benchmark")
            # Compare unrounded synthetic GBP benchmark with the GBP-equivalent offer.
            offer_gbp = Decimal(row["gbp_equivalent_unit"])
            state_key = (request.customer_id, request.request_date)
            if state_key not in states:
                states[state_key] = customer_state_at(
                    session, demand.id, request.customer_id, request.request_date)
            customer_state = states[state_key]
            probability = acceptance_probability(float(offer_gbp / market_gbp), float(customer.price_sensitivity),
                                                 float(product.pricing_sensitivity) *
                                                 float(customer_state["price_sensitivity_multiplier"]),
                                                 config.relationship_by_size[customer.size] +
                                                 float(customer_state["relationship_delta"]),
                                                 config.propensity_by_customer.get(customer.code, 0.0),
                                                 product.lead_days, config)
            snapshot = {
                "request_reference": request.reference, "pricing_run": pricing.name, "proposal_id": proposal.id,
                "pricing_policy_hash": pricing.config_hash, "customer_code": customer.code, "sku": product.sku,
                "region": customer.region, "size": customer.size, "quantity": request.quantity,
                "currency": row["currency"], "offered_unit": row["transaction_unit"],
                "offered_total": row["transaction_total"], "indicative_gbp_total": row["indicative_gbp_total"],
                "estimated_standard_cost_gbp": row["adjusted_standard_cost_gbp"],
                "requested_delivery_date": request.delivery_date.isoformat(), "lead_days": product.lead_days,
                "market_unit_gbp": str(market_gbp), "market_index": config.market_index,
                "market_index_date": market_obs.observation_date.isoformat(),
                "market_index_release_date": market_obs.release_date.isoformat() if market_obs.release_date else None,
                "commercial_relationship_delta": str(customer_state["relationship_delta"]),
                "commercial_price_sensitivity_multiplier": str(customer_state["price_sensitivity_multiplier"]),
            }
            session.add(Quotation(run_id=run.id, proposal_id=proposal.id, request_id=request.id,
                                  customer_id=request.customer_id, product_id=request.product_id,
                                  reference="Q-" + request.reference, issue_date=request.request_date,
                                  expiry_date=request.request_date + timedelta(days=config.validity_days),
                                  snapshot_json=json.dumps(snapshot, sort_keys=True, separators=(",", ":")),
                                  probability=probability))
        return run.id


def checked_quotation_run(session: Session, name: str) -> QuotationRun:
    run = session.scalar(select(QuotationRun).where(QuotationRun.name == name))
    if run is None:
        raise ValueError(f"quotation run not found: {name}")
    pricing = session.get(PricingRun, run.pricing_run_id)
    if pricing is None or digest(run.config_json) != run.config_hash or pricing_fingerprint(session, pricing.name)[-1] != run.pricing_hash:
        raise ValueError("quotation input or configuration fingerprint changed")
    return run


def transition(session: Session, quote: Quotation, status: str, when: date, reason: str) -> None:
    if status not in {"accepted", "rejected", "expired", "withdrawn"} or not reason.strip():
        raise ValueError("invalid quotation transition or reason")
    run = session.get(QuotationRun, quote.run_id)
    if run is None or run.state != "generated" or when > run.horizon:
        raise ValueError("transition requires an unsimulated run and date within its horizon")
    if when < quote.issue_date:
        raise ValueError("transition precedes quotation issue")
    if status in {"accepted", "rejected", "withdrawn"} and when > quote.expiry_date:
        raise ValueError("transition occurs after quotation expiry")
    if status == "expired" and when != quote.expiry_date + timedelta(days=1):
        raise ValueError("expiry occurs on the day after expiry date")
    if session.scalar(select(QuotationEvent.id).where(QuotationEvent.quotation_id == quote.id)) is not None:
        raise ValueError("quotation is already closed")
    session.add(QuotationEvent(quotation_id=quote.id, event_date=when, status=status, reason=reason))
    session.flush()


def simulate_conversion(session: Session, run_name: str, seed: int) -> int:
    if not 0 <= seed <= 2147483647:
        raise ValueError("invalid conversion seed")
    with session.begin():
        run = checked_quotation_run(session, run_name)
        if run.state != "generated":
            raise ValueError("quotation run already simulated")
        config = QuotationConfig.model_validate_json(run.config_json)
        quotes = session.scalars(select(Quotation).where(Quotation.run_id == run.id).order_by(Quotation.id)).all()
        for quote in quotes:
            if session.scalar(select(QuotationEvent.id).where(QuotationEvent.quotation_id == quote.id)) is not None:
                continue
            snapshot = json.loads(quote.snapshot_json)
            ref = snapshot["request_reference"]
            quote.decision_draw = float(decision_rng(seed, ref, "decision").random())
            delays = config.response_days_by_size[snapshot["size"]]
            quote.response_delay = int(decision_rng(seed, ref, "timing").choice(delays))
            response_date = quote.issue_date + timedelta(days=quote.response_delay)
            if response_date <= quote.expiry_date and response_date <= run.horizon:
                accepted = quote.decision_draw < quote.probability
                transition(session, quote, "accepted" if accepted else "rejected", response_date,
                           "customer_accepted" if accepted else "customer_rejected")
            elif quote.expiry_date + timedelta(days=1) <= run.horizon:
                transition(session, quote, "expired", quote.expiry_date + timedelta(days=1), "no_response_before_expiry")
        run.seed = seed
        run.state = "simulated"
        return len(quotes)
