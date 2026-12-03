"""Reproducible run-scoped commercial events and dated customer projections."""

import hashlib
import json
import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.event_config import (
    EVENT_TYPES,
    CommercialEventConfig,
    InjectedCommercialEvent,
)
from enterprisesim.commercial.event_models import (
    CommercialEvent,
    CommercialEventRun,
    CustomerStateProjection,
)
from enterprisesim.manufacturing.active import digest
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.models import Customer, Product

D = Decimal
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
TEMPORARY_EVENTS = {
    "customer_expansion", "customer_contraction", "major_contract_award",
    "competitive_pressure", "relationship_improvement",
}


def canonical_event_config(config: CommercialEventConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def event_random_stream(seed: int, run_name: str, purpose: str) -> np.random.Generator:
    key = f"commercial-events-v1|{seed}|{run_name}|{purpose}".encode("utf-8")
    return np.random.default_rng(int.from_bytes(hashlib.sha256(key).digest()[:16], "big"))


def _event_count(profiles: int, months: int, seed: int, run_name: str,
                 config: CommercialEventConfig) -> int:
    rng = event_random_stream(seed, run_name, "count")
    estimate = profiles * months * float(config.events_per_customer_month)
    if estimate == 0:
        return 0
    return min(int(rng.poisson(estimate)), config.maximum_events)


def generate_stochastic_events(
    customers: list[tuple[Customer, CustomerProfile]],
    products: list[tuple[Product, ProductProfile]],
    start_date: date,
    end_date: date,
    seed: int,
    run_name: str,
    config: CommercialEventConfig,
) -> list[InjectedCommercialEvent]:
    months = (end_date.year - start_date.year) * 12 + end_date.month - start_date.month + 1
    count = _event_count(len(customers), months, seed, run_name, config)
    rng = event_random_stream(seed, run_name, "events")
    weights = np.array([float(config.event_weights[name]) for name in EVENT_TYPES], dtype=float)
    weights /= weights.sum()
    customer_names = [profile.code for _, profile in customers]
    product_names = [profile.sku for _, profile in products]
    span = (end_date - start_date).days + 1
    result = []
    count = min(count, len(customer_names))
    selected_customers = rng.choice(customer_names, count, replace=False).tolist() if count else []
    for index, customer_code in enumerate(selected_customers):
        event_type = EVENT_TYPES[int(rng.choice(len(EVENT_TYPES), p=weights))]
        severity_range = config.magnitudes[event_type]
        severity = D(str(rng.uniform(float(severity_range.minimum), float(severity_range.maximum)))).quantize(
            D("0.0001"), rounding=ROUND_HALF_UP)
        severity = min(severity_range.maximum, max(severity_range.minimum, severity))
        duration_range = config.durations_days[event_type]
        duration = int(rng.integers(int(duration_range.minimum), int(duration_range.maximum) + 1))
        effective = start_date + timedelta(days=int(rng.integers(0, span)))
        end = min(effective + timedelta(days=duration), end_date) if duration else None
        product_sku = None
        parameters: dict[str, str | int | float] = {}
        if event_type == "major_contract_award":
            product_sku = product_names[int(rng.integers(0, len(product_names)))]
            quantity_range = config.contract_monthly_quantity
            parameters["monthly_quantity"] = int(rng.integers(
                math.ceil(quantity_range.minimum), math.floor(quantity_range.maximum) + 1))
        if event_type == "contract_cancellation":
            awards = [event for event in result
                      if event.event_type == "major_contract_award"
                      and event.customer_code == customer_code
                      and event.effective_date < effective]
            if not awards:
                if span < 2 or len(result) + 2 > config.maximum_events:
                    continue
                effective = max(effective, start_date + timedelta(days=1))
                product_sku = product_names[int(rng.integers(0, len(product_names)))]
                quantity_range = config.contract_monthly_quantity
                monthly_quantity = int(rng.integers(
                    math.ceil(quantity_range.minimum), math.floor(quantity_range.maximum) + 1))
                award_key = f"stochastic-prerequisite-award-{index + 1:05d}"
                result.append(InjectedCommercialEvent(
                    event_id=award_key, event_type="major_contract_award",
                    customer_code=customer_code, product_sku=product_sku,
                    effective_date=start_date, severity=D(0),
                    parameters={"monthly_quantity": monthly_quantity},
                    reason_code="synthetic_cancellation_prerequisite",
                ))
                parameters["contract_event_id"] = award_key
                severity = D(0)
                end = None
            else:
                award = awards[-1]
                product_sku = award.product_sku
                parameters["contract_event_id"] = award.event_id
                severity = D(0)
                end = None
        result.append(InjectedCommercialEvent(
            event_id=f"stochastic-{index + 1:05d}", event_type=event_type,
            customer_code=customer_code, product_sku=product_sku,
            effective_date=effective, end_date=end, severity=severity,
            parameters=parameters, reason_code="synthetic_stochastic_event",
        ))
    return result


def _event_payload(event: InjectedCommercialEvent) -> dict:
    return event.model_dump(mode="json")


def _event_state_change(state: dict, event: InjectedCommercialEvent) -> dict:
    updated = dict(state)
    severity = event.severity
    kind = event.event_type
    if kind == "customer_acquisition":
        if updated["activity_status"] != "inactive":
            raise ValueError(f"customer acquisition requires an inactive prospect: {event.customer_code}")
        updated["activity_status"] = "active"
        updated["demand_multiplier"] = D(1) + severity
    elif kind == "customer_loss":
        if updated["activity_status"] != "active":
            raise ValueError(f"customer loss requires an active customer: {event.customer_code}")
        updated["activity_status"] = "inactive"
    elif kind == "customer_expansion":
        if updated["activity_status"] != "active":
            raise ValueError(f"cannot expand inactive customer: {event.customer_code}")
        updated["demand_multiplier"] *= D(1) + severity
    elif kind == "customer_contraction":
        if updated["activity_status"] != "active" or severity >= 1:
            raise ValueError(f"invalid contraction for customer: {event.customer_code}")
        updated["demand_multiplier"] *= D(1) - severity
    elif kind == "credit_deterioration":
        risk = updated["credit_risk"]
        if RISK_ORDER[risk] >= RISK_ORDER["high"]:
            raise ValueError(f"credit deterioration cannot worsen high-risk customer: {event.customer_code}")
        updated["credit_risk"] = "medium" if risk == "low" else "high"
    elif kind == "customer_insolvency":
        updated["activity_status"] = "inactive"
        updated["credit_risk"] = "high"
        updated["credit_restricted"] = True
    elif kind == "competitive_pressure":
        updated["relationship_delta"] -= severity
        updated["price_sensitivity_multiplier"] *= D(1) + severity
    elif kind == "relationship_improvement":
        updated["relationship_delta"] += severity
    return updated


def _reverse_temporary_change(state: dict, event: InjectedCommercialEvent) -> dict:
    updated = dict(state)
    if event.event_type == "customer_expansion":
        updated["demand_multiplier"] /= D(1) + event.severity
    elif event.event_type == "customer_contraction":
        updated["demand_multiplier"] /= D(1) - event.severity
    elif event.event_type == "competitive_pressure":
        updated["relationship_delta"] += event.severity
        updated["price_sensitivity_multiplier"] /= D(1) + event.severity
    elif event.event_type == "relationship_improvement":
        updated["relationship_delta"] -= event.severity
    return updated


def _state_change_at(
    session: Session,
    company_run: CompanySimulationRun,
    customer: Customer,
    event: InjectedCommercialEvent,
    event_id: int,
    when: date,
    sequence: int,
    state: dict,
) -> dict:
    updated = (_reverse_temporary_change(state, event) if when > event.effective_date
               else _event_state_change(state, event))
    session.add(CustomerStateProjection(
        company_run_id=company_run.id, customer_id=customer.id, event_id=event_id,
        effective_date=when, sequence=sequence,
        activity_status=updated["activity_status"],
        demand_multiplier=updated["demand_multiplier"],
        relationship_delta=updated["relationship_delta"],
        price_sensitivity_multiplier=updated["price_sensitivity_multiplier"],
        credit_risk=updated["credit_risk"],
        credit_restricted=updated["credit_restricted"],
    ))
    return updated


def persist_event_scenario(
    session: Session,
    company_run: CompanySimulationRun,
    customers: list[tuple[Customer, CustomerProfile]],
    products: list[tuple[Product, ProductProfile]],
    injected_events: list[InjectedCommercialEvent],
    event_seed: int | None,
    config: CommercialEventConfig,
) -> tuple[CommercialEventRun, dict[str, int]]:
    if event_seed is not None and not 0 <= event_seed <= 2147483647:
        raise ValueError("invalid commercial-event seed")
    if not injected_events and event_seed is None:
        raise ValueError("commercial event scenario requires explicit events or an event seed")
    if injected_events and event_seed is not None:
        raise ValueError("explicit and stochastic event inputs cannot be mixed in one run")
    mode = "stochastic" if event_seed is not None else "explicit"
    events = (generate_stochastic_events(
        customers, products, company_run.start_date, company_run.end_date, event_seed,
        company_run.name, config) if event_seed is not None else injected_events)
    if len(events) > config.maximum_events:
        raise ValueError("commercial event count exceeds configured maximum")
    customer_by_code = {profile.code: (customer, profile) for customer, profile in customers}
    product_by_sku = {profile.sku: (product, profile) for product, profile in products}
    if len({event.event_id for event in events}) != len(events):
        raise ValueError("commercial event identifiers must be unique within a run")
    for event in events:
        if not company_run.start_date <= event.effective_date <= company_run.end_date:
            raise ValueError(f"event date is outside company run horizon: {event.event_id}")
        if event.end_date and event.end_date > company_run.end_date:
            raise ValueError(f"event end date is outside company run horizon: {event.event_id}")
        if event.customer_code and event.customer_code not in customer_by_code:
            raise ValueError(f"unknown event customer code: {event.customer_code}")
        if event.product_sku and event.product_sku not in product_by_sku:
            raise ValueError(f"unknown event product SKU: {event.product_sku}")
        if event.severity > 1:
            raise ValueError(f"event severity must not exceed one: {event.event_id}")
    config_json = canonical_event_config(config)
    config_hash = digest(config_json)
    inputs = {
        "mode": mode, "config_hash": config_hash, "event_seed": event_seed,
        "events": [_event_payload(event) for event in events],
    }
    input_hash = digest(json.dumps(inputs, sort_keys=True, separators=(",", ":")))
    event_run = CommercialEventRun(
        company_run_id=company_run.id, mode=mode, config_version=config.version,
        config_hash=config_hash, config_json=config_json, input_hash=input_hash,
        event_seed=event_seed,
    )
    session.add(event_run)
    session.flush()
    event_records: list[tuple[InjectedCommercialEvent, CommercialEvent]] = []
    event_ids: dict[str, int] = {}
    for event in sorted(events, key=lambda row: (row.effective_date, row.event_id)):
        target_customer = customer_by_code[event.customer_code][0] if event.customer_code else None
        target_product = product_by_sku[event.product_sku][0] if event.product_sku else None
        fingerprint = digest(json.dumps(
            {"config_hash": config_hash, "event": _event_payload(event)},
            sort_keys=True, separators=(",", ":"),
        ))
        record = CommercialEvent(
            event_run_id=event_run.id, event_key=event.event_id, event_type=event.event_type,
            customer_id=target_customer.id if target_customer else None,
            product_id=target_product.id if target_product else None, region=event.region,
            effective_date=event.effective_date, end_date=event.end_date, severity=event.severity,
            parameters_json=json.dumps(event.parameters, sort_keys=True, separators=(",", ":")),
            reason_code=event.reason_code, source=mode, config_hash=fingerprint,
        )
        session.add(record)
        event_records.append((event, record))
    session.flush()
    for event, record in event_records:
        event_ids[event.event_id] = record.id
    for event, record in event_records:
        if event.event_type == "contract_cancellation":
            award_key = str(event.parameters["contract_event_id"])
            award = next((candidate for candidate in events
                          if candidate.event_id == award_key and candidate.event_type == "major_contract_award"), None)
            if award is None or award.effective_date >= event.effective_date:
                raise ValueError(f"contract cancellation has no earlier matching award: {event.event_id}")
            if award.customer_code != event.customer_code or award.product_sku != event.product_sku:
                raise ValueError(f"contract cancellation target differs from award: {event.event_id}")
            if award.end_date is not None and event.effective_date > award.end_date:
                raise ValueError(f"contract cancellation occurs after the award expiry: {event.event_id}")

    customer_events: dict[int, list[tuple[InjectedCommercialEvent, int]]] = defaultdict(list)
    acquisition_ids = {customer_by_code[e.customer_code][0].id for e in events
                       if e.event_type == "customer_acquisition" and e.customer_code}
    for event, record in event_records:
        if event.customer_code:
            customer, _ = customer_by_code[event.customer_code]
            customer_events[customer.id].append((event, record.id))
        elif event.region:
            for customer, profile in customers:
                if profile.region == event.region:
                    customer_events[customer.id].append((event, record.id))

    for customer, profile in customers:
        timeline = customer_events.get(customer.id, [])
        if not timeline:
            continue
        initial = {
            "activity_status": "inactive" if customer.id in acquisition_ids else "active",
            "demand_multiplier": D(1),
            "relationship_delta": D(0),
            "price_sensitivity_multiplier": D(1),
            "credit_risk": profile.risk,
            "credit_restricted": False,
        }
        by_date_sequence: dict[date, int] = defaultdict(int)
        if customer.id in acquisition_ids:
            session.add(CustomerStateProjection(
                company_run_id=company_run.id, customer_id=customer.id, event_id=None,
                effective_date=company_run.start_date, sequence=0,
                activity_status="inactive", demand_multiplier=D(1), relationship_delta=D(0),
                price_sensitivity_multiplier=D(1), credit_risk=profile.risk, credit_restricted=False,
            ))
        state = initial
        actions: list[tuple[date, str, InjectedCommercialEvent, int]] = []
        for event, event_id in timeline:
            actions.append((event.effective_date, event.event_id, event, event_id))
            if event.end_date is not None:
                reverse_date = event.end_date + timedelta(days=1)
                if reverse_date <= company_run.end_date:
                    actions.append((reverse_date, event.event_id + "~end", event, event_id))
        for when, _, event, event_id in sorted(actions, key=lambda item: (item[0], item[1])):
            by_date_sequence[when] += 1
            state = _state_change_at(
                session, company_run, customer, event, event_id,
                when, by_date_sequence[when], state,
            )
    session.flush()
    return event_run, event_ids


def customer_state_at(
    session: Session,
    company_run_id: int,
    customer_id: int,
    as_of: date,
) -> dict:
    company_run = session.get(CompanySimulationRun, company_run_id)
    if company_run is None:
        raise ValueError(f"company simulation run not found: {company_run_id}")
    if as_of < company_run.start_date:
        raise ValueError("customer state date precedes company simulation horizon")
    projection = session.scalar(
        select(CustomerStateProjection).where(
            CustomerStateProjection.company_run_id == company_run_id,
            CustomerStateProjection.customer_id == customer_id,
            CustomerStateProjection.effective_date <= as_of,
        ).order_by(
            CustomerStateProjection.effective_date.desc(),
            CustomerStateProjection.sequence.desc(),
            CustomerStateProjection.id.desc(),
        ).limit(1)
    )
    if projection is not None:
        return {
            "activity_status": projection.activity_status,
            "demand_multiplier": projection.demand_multiplier,
            "relationship_delta": projection.relationship_delta,
            "price_sensitivity_multiplier": projection.price_sensitivity_multiplier,
            "credit_risk": projection.credit_risk,
            "credit_restricted": projection.credit_restricted,
        }
    profile = session.get(CustomerProfile, customer_id)
    if profile is None:
        raise ValueError(f"customer state profile not found: {customer_id}")
    return {
        "activity_status": "active", "demand_multiplier": D(1),
        "relationship_delta": D(0), "price_sensitivity_multiplier": D(1),
        "credit_risk": profile.risk, "credit_restricted": False,
    }


def event_rows(session: Session, company_run_name: str, as_of: date) -> dict:
    run = session.scalar(select(CompanySimulationRun).where(CompanySimulationRun.name == company_run_name))
    if run is None:
        raise ValueError(f"company simulation run not found: {company_run_name}")
    if as_of > run.end_date:
        raise ValueError("as-of date exceeds company simulation horizon")
    event_run = session.scalar(select(CommercialEventRun).where(
        CommercialEventRun.company_run_id == run.id))
    if event_run is None:
        return {"company_run": run.name, "as_of": as_of.isoformat(), "mode": None, "events": []}
    events = session.scalars(select(CommercialEvent).where(
        CommercialEvent.event_run_id == event_run.id,
        CommercialEvent.effective_date <= as_of,
    ).order_by(CommercialEvent.effective_date, CommercialEvent.event_key)).all()
    customer_names = {customer.id: customer.name for customer in session.scalars(
        select(Customer).join(CustomerProfile, CustomerProfile.customer_id == Customer.id)
        .where(Customer.company_id == run.company_id))}
    return {
        "company_run": run.name, "as_of": as_of.isoformat(), "mode": event_run.mode,
        "config_version": event_run.config_version, "config_hash": event_run.config_hash,
        "events": [{
            "event_id": event.event_key, "event_type": event.event_type,
            "customer_id": event.customer_id,
            "customer": customer_names.get(event.customer_id) if event.customer_id else None,
            "product_id": event.product_id, "region": event.region,
            "effective_date": event.effective_date.isoformat(),
            "end_date": event.end_date.isoformat() if event.end_date else None,
            "severity": str(event.severity), "parameters": json.loads(event.parameters_json),
            "reason_code": event.reason_code, "source": event.source,
        } for event in events],
    }


def customer_state_report(session: Session, company_run_name: str, as_of: date) -> dict:
    run = session.scalar(select(CompanySimulationRun).where(CompanySimulationRun.name == company_run_name))
    if run is None:
        raise ValueError(f"company simulation run not found: {company_run_name}")
    if as_of > run.end_date:
        raise ValueError("as-of date exceeds company simulation horizon")
    rows = session.execute(
        select(Customer, CustomerProfile).join(CustomerProfile, CustomerProfile.customer_id == Customer.id)
        .where(Customer.company_id == run.company_id).order_by(CustomerProfile.code)
    ).all()
    states = []
    for customer, profile in rows:
        state = customer_state_at(session, run.id, customer.id, as_of)
        states.append({
            "customer_id": customer.id, "customer_code": profile.code, "customer": customer.name,
            "as_of": as_of.isoformat(), **{key: str(value) for key, value in state.items()},
        })
    return {"company_run": run.name, "as_of": as_of.isoformat(), "customers": states}
