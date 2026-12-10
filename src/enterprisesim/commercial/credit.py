"""Dated, run-isolated credit assessment and reservation services."""

import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit_config import (
    CreditConfig,
    CreditPolicy,
    load_credit_config,
    policy_fingerprint,
)
from enterprisesim.commercial.credit_models import (
    CreditDecision,
    CreditExposureSnapshot,
    CreditManualOverride,
    CreditReservation,
    CreditReservationEvent,
    CreditRun,
    CustomerCreditExposure,
)
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.execution_locks import lock_execution_branches_for_commercial_change
from enterprisesim.commercial.events import customer_state_at
from enterprisesim.commercial.health import load_health_config
from enterprisesim.commercial.order_models import SalesOrder, SalesOrderCancellation, SalesOrderLine
from enterprisesim.commercial.order_models import OrderRun
from enterprisesim.commercial.orders import checked_order_run, order_rows
from enterprisesim.manufacturing.active import digest
from enterprisesim.manufacturing.models import CustomerProfile
from enterprisesim.models import Company, Customer

D = Decimal
CENT = D("0.01")


def _allocate_cents(total: Decimal, weights: list[Decimal], tie_breakers: list[str]) -> list[Decimal]:
    if not weights or sum(weights, D(0)) <= 0:
        raise ValueError("credit exposure allocation weights must be positive")
    total_cents = int((total * 100).to_integral_exact())
    exact = [D(total_cents) * weight / sum(weights, D(0)) for weight in weights]
    allocated = [int(value) for value in exact]
    remainder = total_cents - sum(allocated)
    for index in sorted(range(len(weights)), key=lambda i: (-(exact[i] - allocated[i]), tie_breakers[i]))[:remainder]:
        allocated[index] += 1
    return [D(value) / 100 for value in allocated]


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def generate_demonstration_snapshot(
    session: Session,
    company_name: str,
    name: str,
    snapshot_date: date,
    health_profile: str,
    reference_amount_gbp: Decimal = D("12000000.00"),
    credit_config: CreditConfig | None = None,
) -> dict:
    config = credit_config or load_credit_config()
    health = load_health_config()
    if health_profile not in health.profiles:
        raise ValueError("health profile must be healthy, normal or distressed")
    if snapshot_date <= date(2021, 1, 1):
        raise ValueError("synthetic credit snapshots must be dated after the opening receivables date")
    if not name.strip() or len(name) > 100:
        raise ValueError("invalid credit exposure snapshot name")
    if reference_amount_gbp <= 0 or reference_amount_gbp != reference_amount_gbp.quantize(CENT):
        raise ValueError("synthetic reference exposure must be positive GBP to two decimal places")

    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        profile_rows = session.execute(
            select(Customer, CustomerProfile)
            .join(CustomerProfile, CustomerProfile.customer_id == Customer.id)
            .where(Customer.company_id == company.id)
            .order_by(CustomerProfile.code)
        ).all()
        if not profile_rows:
            raise ValueError("company has no customer profiles")
        health_assumption = health.profiles[health_profile]
        weights = [
            profile.demand_weight if health_assumption.exposure_weight == "demand" else profile.credit_limit
            for _, profile in profile_rows
        ]
        allocations = _allocate_cents(reference_amount_gbp, weights, [p.code for _, p in profile_rows])
        serialized = {
            "version": config.version,
            "date": snapshot_date.isoformat(),
            "profile": health_profile,
            "reference_amount_gbp": str(reference_amount_gbp),
            "weights": health_assumption.exposure_weight,
            "health_profile": health_assumption.model_dump(mode="json"),
            "max_overdue_days": config.synthetic_max_overdue_days_by_profile[health_profile],
        }
        fingerprint = digest(json.dumps(serialized, sort_keys=True, separators=(",", ":")))
        existing = session.scalar(select(CreditExposureSnapshot).where(CreditExposureSnapshot.name == name))
        if existing is not None:
            if (existing.company_id != company.id or existing.snapshot_date != snapshot_date
                    or existing.health_profile != health_profile
                    or existing.reference_amount_gbp != reference_amount_gbp
                    or existing.config_hash != fingerprint):
                raise ValueError("credit snapshot name already exists with different assumptions")
            return {"snapshot": name, "date": snapshot_date.isoformat(), "profile": health_profile,
                    "reference_amount_gbp": str(existing.reference_amount_gbp),
                    "customer_count": len(session.scalars(select(CustomerCreditExposure).where(
                        CustomerCreditExposure.snapshot_id == existing.id)).all()),
                    "idempotent_replay": True}
        snapshot = CreditExposureSnapshot(
            name=name, company_id=company.id, snapshot_date=snapshot_date,
            source="synthetic_demonstration", health_profile=health_profile,
            reference_amount_gbp=reference_amount_gbp, config_version=config.version,
            config_hash=fingerprint,
        )
        session.add(snapshot)
        session.flush()
        for (customer, profile), amount in zip(profile_rows, allocations):
            overdue_1_30 = (amount * health_assumption.overdue_1_30).quantize(CENT, rounding=ROUND_HALF_UP)
            overdue_31_plus = (amount * health_assumption.overdue_31_plus).quantize(CENT, rounding=ROUND_HALF_UP)
            current = amount - overdue_1_30 - overdue_31_plus
            max_days = config.synthetic_max_overdue_days_by_profile[health_profile]
            session.add(CustomerCreditExposure(
                snapshot_id=snapshot.id, customer_id=customer.id, current_gbp=current,
                overdue_1_30_gbp=overdue_1_30, overdue_31_plus_gbp=overdue_31_plus,
                max_overdue_days=max_days if overdue_31_plus > 0 else (
                    30 if overdue_1_30 > 0 else 0
                ),
                risk_classification=profile.risk, payment_days=profile.payment_days,
            ))
        session.flush()
        saved = session.scalars(select(CustomerCreditExposure).where(
            CustomerCreditExposure.snapshot_id == snapshot.id)).all()
        if sum((row.current_gbp + row.overdue_1_30_gbp + row.overdue_31_plus_gbp for row in saved), D(0)) != reference_amount_gbp:
            raise ValueError("synthetic customer exposure does not reconcile to the reference amount")
        return {"snapshot": name, "date": snapshot_date.isoformat(), "profile": health_profile,
                "reference_amount_gbp": str(reference_amount_gbp), "customer_count": len(saved),
                "source": "synthetic demonstration assumption; not verified 2026 receivables"}


def _order_population(session: Session, order_run_name: str, as_of: date) -> tuple[object, dict[int, dict]]:
    order_run, rows = order_rows(session, order_run_name, as_of)
    grouped: dict[int, dict] = {}
    for row in rows:
        item = grouped.setdefault(row["order_id"], {
            "customer_id": row["customer_id"], "order_reference": row["order"],
            "quantity": 0, "transaction_amount": D(0), "gbp_amount": D(0),
            "line_count": 0, "rows": [],
        })
        item["quantity"] += row["outstanding_quantity"]
        item["transaction_amount"] += row["outstanding_transaction_value"]
        item["gbp_amount"] += row["outstanding_frozen_gbp_value"]
        item["line_count"] += 1
        item["rows"].append(row)
    return order_run, {key: value for key, value in grouped.items() if value["quantity"] > 0}


def _effective_customer_override(policy: CreditPolicy, code: str, when: date):
    eligible = [
        override for override in policy.customer_overrides
        if override.customer_code == code
        and date.fromisoformat(override.effective_from) <= when
        and (override.effective_to is None or when <= date.fromisoformat(override.effective_to))
    ]
    return max(eligible, key=lambda item: item.effective_from) if eligible else None


def _reservation_balance(session: Session, reservation: CreditReservation, when: date) -> tuple[Decimal, Decimal, int]:
    events = session.scalars(select(CreditReservationEvent).where(
        CreditReservationEvent.reservation_id == reservation.id,
        CreditReservationEvent.event_date <= when,
    )).all()
    transaction = D(0)
    gbp = D(0)
    quantity = 0
    for event in events:
        sign = 1 if event.event_type == "reserve" else -1
        transaction += sign * event.transaction_amount
        gbp += sign * event.gbp_amount
        quantity += sign * event.quantity
    if transaction < 0 or gbp < 0 or quantity < 0:
        raise ValueError("credit reservation event history has a negative balance")
    return transaction, gbp, quantity


def _adjust_reservation(
    session: Session,
    credit_run: CreditRun,
    order: SalesOrder,
    order_data: dict,
    when: date,
    decision_id: int,
    approved: bool,
) -> None:
    reservation = session.scalar(select(CreditReservation).where(
        CreditReservation.run_id == credit_run.id,
        CreditReservation.order_id == order.id,
    ))
    if reservation is None and not approved:
        return
    if reservation is None:
        reservation = CreditReservation(
            run_id=credit_run.id, order_id=order.id, customer_id=order.customer_id,
            currency_code=order.currency_code,
            original_quantity=sum(row["ordered_quantity"] for row in order_data["rows"]),
            original_transaction_amount=order.transaction_total,
            original_gbp_amount=order.frozen_gbp_total,
            created_date=when,
        )
        session.add(reservation)
        session.flush()
    active_tx, active_gbp, active_qty = _reservation_balance(session, reservation, when)
    target_tx = order_data["transaction_amount"] if approved else D(0)
    target_gbp = order_data["gbp_amount"] if approved else D(0)
    target_qty = order_data["quantity"] if approved else 0
    delta_tx, delta_gbp, delta_qty = target_tx - active_tx, target_gbp - active_gbp, target_qty - active_qty
    if delta_tx == 0 and delta_gbp == 0 and delta_qty == 0:
        return
    if delta_tx < 0 or delta_gbp < 0 or delta_qty < 0:
        event_type = "release"
        tx_value, gbp_value, quantity = -delta_tx, -delta_gbp, -delta_qty
    else:
        event_type = "reserve"
        tx_value, gbp_value, quantity = delta_tx, delta_gbp, delta_qty
    session.add(CreditReservationEvent(
        reservation_id=reservation.id, event_date=when, event_type=event_type,
        transaction_amount=tx_value, gbp_amount=gbp_value, quantity=quantity,
        idempotency_key=f"decision:{decision_id}",
        reason="approved_order" if event_type == "reserve" else "decision_reassessment",
    ))


def _assessment_run(
    session: Session,
    name: str,
    order_run_name: str,
    snapshot_name: str,
    policy: CreditPolicy,
    policy_hash: str,
    config: CreditConfig,
    when: date,
    reassess: bool,
) -> tuple[CreditRun, object, CreditExposureSnapshot, dict[int, dict], bool]:
    if not name.strip() or len(name) > 100:
        raise ValueError("invalid credit run name")
    order_run, population = _order_population(session, order_run_name, when)
    snapshot = session.scalar(select(CreditExposureSnapshot).where(CreditExposureSnapshot.name == snapshot_name))
    if snapshot is None:
        raise ValueError(f"credit exposure snapshot not found: {snapshot_name}")
    demand = session.get(CompanySimulationRun, order_run.company_run_id)
    if demand is None or snapshot.company_id != demand.company_id:
        raise ValueError("credit snapshot belongs to a different company")
    all_orders = session.scalars(select(SalesOrder).where(SalesOrder.run_id == order_run.id)).all()
    if all_orders and snapshot.snapshot_date >= min(order.created_date for order in all_orders):
        raise ValueError("credit exposure snapshot must predate order activity")
    if when < snapshot.snapshot_date or (when - snapshot.snapshot_date).days > config.maximum_snapshot_age_days:
        raise ValueError("credit exposure snapshot is not valid for this assessment date")
    if snapshot.source != "synthetic_demonstration":
        raise ValueError("unsupported credit exposure source")
    input_hash = digest(json.dumps(
        {"order_run": order_run.id, "snapshot_hash": snapshot.config_hash, "policy_hash": policy_hash},
        sort_keys=True, separators=(",", ":"),
    ))
    existing = session.scalar(select(CreditRun).where(CreditRun.name == name))
    if existing is not None:
        if (existing.order_run_id != order_run.id or existing.snapshot_id != snapshot.id
                or existing.policy_hash != policy_hash or existing.input_hash != input_hash):
            raise ValueError("credit run name already exists with different inputs")
        if not reassess:
            return existing, order_run, snapshot, population, True
        prior = session.scalar(select(CreditDecision.decision_date).where(
            CreditDecision.run_id == existing.id).order_by(
            CreditDecision.decision_date.desc(), CreditDecision.id.desc()).limit(1))
        if prior is not None and when < prior:
            raise ValueError("credit reassessment date must not precede the previous decision")
        return existing, order_run, snapshot, population, False
    credit_run = CreditRun(
        name=name, order_run_id=order_run.id, snapshot_id=snapshot.id,
        policy_name=policy.name, policy_version=policy.version,
        policy_hash=policy_hash, policy_json=policy.model_dump_json(exclude_none=False),
        input_hash=input_hash, horizon=order_run.horizon,
    )
    session.add(credit_run)
    session.flush()
    return credit_run, order_run, snapshot, population, False


def _decide(
    policy: CreditPolicy,
    customer_profile: CustomerProfile,
    exposure: CustomerCreditExposure,
    override,
    exposure_before: Decimal,
    reservations_before: Decimal,
    proposed: Decimal,
    event_risk: str | None = None,
    event_restricted: bool = False,
) -> dict:
    risk = (override.risk_classification if override and override.risk_classification
            else event_risk or exposure.risk_classification)
    if risk not in policy.risk_rules:
        raise ValueError(f"unsupported customer risk classification: {risk}")
    rule = policy.risk_rules[risk]
    credit_limit = _money(
        override.credit_limit_gbp if override and override.credit_limit_gbp is not None else
        customer_profile.credit_limit * policy.customer_limit_multiplier * rule.credit_limit_multiplier
    )
    receivables = exposure.current_gbp + exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp
    overdue = exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp
    overdue_ratio = overdue / receivables if receivables else D(0)
    available = _money(credit_limit * rule.max_utilisation - exposure_before)
    reasons: list[str] = []
    proposed_after = exposure_before + proposed
    status = "approved"
    restricted = event_restricted or (
        override.restricted if override and override.restricted is not None else False)
    action = "reject" if restricted else rule.high_risk_action
    if restricted:
        reasons.append("customer_restricted")
        status = "rejected"
    elif risk == "high" and action == "reject":
        reasons.append("high_risk_restricted")
        status = "rejected"
    elif risk == "high" and action == "hold":
        reasons.append("high_risk_manual_review")
        status = "held"
    if overdue_ratio > rule.max_overdue_ratio:
        reasons.append("overdue_ratio_exceeded")
        status = "held" if status == "approved" else status
    if exposure.max_overdue_days > rule.max_overdue_invoice_age_days:
        reasons.append("overdue_age_exceeded")
        status = "held" if status == "approved" else status
    if rule.manual_review_threshold_gbp is not None and proposed > rule.manual_review_threshold_gbp:
        reasons.append("manual_review_threshold")
        status = "held" if status == "approved" else status
    if proposed_after > credit_limit * rule.max_utilisation:
        reasons.append("maximum_utilisation_exceeded")
        status = "rejected"
    return {
        "status": status, "risk": risk, "credit_limit": credit_limit,
        "receivables": receivables, "overdue": overdue, "overdue_ratio": overdue_ratio,
        "max_overdue_days": exposure.max_overdue_days,
        "reservations_before": reservations_before,
        "exposure_before": exposure_before, "proposed": proposed,
        "exposure_after": proposed_after if status == "approved" else None,
        "available": available, "reasons": reasons or ["within_policy"],
    }


def _assess(
    session: Session,
    credit_run: CreditRun,
    order_run,
    snapshot: CreditExposureSnapshot,
    population: dict[int, dict],
    policy: CreditPolicy,
    when: date,
) -> dict:
    exposure_rows = session.scalars(select(CustomerCreditExposure).where(
        CustomerCreditExposure.snapshot_id == snapshot.id)).all()
    exposures = {row.customer_id: row for row in exposure_rows}
    demand = session.get(CompanySimulationRun, order_run.company_run_id)
    if demand is None:
        raise ValueError("company simulation run is missing")
    profiles = {profile.customer_id: profile for profile in session.scalars(
        select(CustomerProfile).join(Customer).where(Customer.company_id == demand.company_id))}
    customers = {customer.id: customer for customer in session.scalars(
        select(Customer).where(Customer.company_id == demand.company_id))}
    orders = {order.id: order for order in session.scalars(select(SalesOrder).where(
        SalesOrder.run_id == order_run.id))}
    if set(exposures) != set(profiles):
        raise ValueError("credit snapshot does not match the company's customer profiles")
    existing_decisions = session.scalars(select(CreditDecision).where(
        CreditDecision.run_id == credit_run.id)).all()
    latest: dict[int, CreditDecision] = {}
    for decision in existing_decisions:
        if decision.decision_date <= when and (
            decision.order_id not in latest
            or (decision.decision_date, decision.id) > (latest[decision.order_id].decision_date, latest[decision.order_id].id)
        ):
            latest[decision.order_id] = decision
    reservations = session.scalars(select(CreditReservation).where(
        CreditReservation.run_id == credit_run.id)).all()
    reservation_by_order = {item.order_id: item for item in reservations}
    active: dict[int, tuple[Decimal, Decimal, int]] = {}
    totals: dict[int, list[Decimal | int]] = defaultdict(lambda: [D(0), D(0), 0])
    for reservation in reservations:
        balance = _reservation_balance(session, reservation, when)
        active[reservation.order_id] = balance
    created_count = 0
    state_by_customer: dict[int, dict] = {}
    decision_counts: dict[str, int] = defaultdict(int)
    decision_values: dict[str, Decimal] = defaultdict(D)
    order_ids = sorted(
        population,
        key=lambda order_id: (orders[order_id].created_date, orders[order_id].reference, order_id),
    )
    for order_id in order_ids:
        order = orders[order_id]
        order_data = population[order_id]
        if order.created_date > when:
            continue
        prior = latest.get(order_id)
        sequence = (prior.sequence + 1) if prior else 1
        customer_id = order.customer_id
        exposure = exposures.get(customer_id)
        profile = profiles.get(customer_id)
        customer = customers.get(customer_id)
        if exposure is None or profile is None or customer is None:
            raise ValueError(f"credit profile missing for customer id {customer_id}")
        reserved_before = totals[customer_id][1]
        exposure_before = exposure.current_gbp + exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp + reserved_before
        customer_override = _effective_customer_override(policy, profile.code, when)
        if customer_id not in state_by_customer:
            state_by_customer[customer_id] = customer_state_at(session, demand.id, customer_id, when)
        event_state = state_by_customer[customer_id]
        decision_data = _decide(policy, profile, exposure, customer_override, exposure_before,
                                reserved_before, order_data["gbp_amount"],
                                event_state["credit_risk"], event_state["credit_restricted"])
        manual = session.scalar(select(CreditManualOverride).where(
            CreditManualOverride.run_id == credit_run.id,
            CreditManualOverride.order_id == order_id,
            CreditManualOverride.decision_date <= when,
        ).order_by(CreditManualOverride.decision_date.desc(), CreditManualOverride.id.desc()).limit(1))
        if manual is not None:
            decision_data["status"] = manual.status
            decision_data["reasons"] = ["manual_override"]
            decision_data["exposure_after"] = exposure_before + order_data["gbp_amount"] if manual.status == "approved" else None
        if event_state["credit_restricted"]:
            decision_data["status"] = "rejected"
            decision_data["reasons"] = ["commercial_insolvency_restriction"]
            decision_data["exposure_after"] = None
        if prior is not None and prior.status == "approved" and (
            event_state["credit_restricted"] or event_state["credit_risk"] != prior.risk_classification
        ):
            decision_data["status"] = "approved"
            decision_data["reasons"] = ["commercial_commitment_review"]
            decision_data["exposure_after"] = exposure_before + order_data["gbp_amount"]
        decision = CreditDecision(
            run_id=credit_run.id, order_id=order_id, customer_id=customer_id,
            decision_date=when, sequence=sequence, status=decision_data["status"],
            policy_version=policy.version, credit_limit_gbp=decision_data["credit_limit"],
            receivables_gbp=decision_data["receivables"], overdue_gbp=decision_data["overdue"],
            reservations_before_gbp=decision_data["reservations_before"],
            exposure_before_gbp=decision_data["exposure_before"],
            proposed_additional_gbp=decision_data["proposed"],
            exposure_after_approval_gbp=decision_data["exposure_after"],
            available_credit_gbp=decision_data["available"],
            overdue_ratio=decision_data["overdue_ratio"],
            max_overdue_days=decision_data["max_overdue_days"],
            payment_days=exposure.payment_days,
            risk_classification=decision_data["risk"],
            reason_codes_json=json.dumps(decision_data["reasons"], separators=(",", ":")),
        )
        session.add(decision)
        session.flush()
        _adjust_reservation(session, credit_run, order, order_data, when, decision.id,
                            decision.status == "approved")
        # Keep the in-memory customer exposure current for the next order in the deterministic sequence.
        current_reservation = reservation_by_order.get(order_id)
        if current_reservation is None:
            current_reservation = session.scalar(select(CreditReservation).where(
                CreditReservation.run_id == credit_run.id, CreditReservation.order_id == order_id))
        if current_reservation is None:
            active_tx, active_gbp, active_qty = D(0), D(0), 0
        else:
            active_tx, active_gbp, active_qty = _reservation_balance(session, current_reservation, when)
        totals[customer_id][0] += active_tx
        totals[customer_id][1] += active_gbp
        totals[customer_id][2] += active_qty
        active[order_id] = (active_tx, active_gbp, active_qty)
        reservation_by_order[order_id] = current_reservation
        created_count += 1
        decision_counts[decision.status] += 1
        decision_values[decision.status] += order_data["gbp_amount"]
    session.flush()
    return {
        "credit_run": credit_run.name, "order_run": order_run.name,
        "policy": policy.name, "policy_version": policy.version, "as_of": when.isoformat(),
        "assessed_orders": created_count,
        "decisions": {key: {"count": decision_counts[key], "outstanding_frozen_gbp": str(decision_values[key])}
                      for key in ("approved", "held", "rejected")},
    }


def assess_credit(
    session: Session,
    order_run_name: str,
    snapshot_name: str,
    run_name: str,
    policy_name: str,
    when: date,
    credit_config: CreditConfig | None = None,
    reassess: bool = False,
) -> dict:
    config = credit_config or load_credit_config()
    policy = config.policies.get(policy_name)
    if policy is None:
        raise ValueError(f"credit policy not found: {policy_name}")
    fingerprint = policy_fingerprint(policy)
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        credit_run, order_run, snapshot, population, replay = _assessment_run(
            session, run_name, order_run_name, snapshot_name, policy, fingerprint, config, when, reassess)
        if replay:
            return {"credit_run": run_name, "order_run": order_run_name, "policy": policy_name,
                    "as_of": when.isoformat(), "idempotent_replay": True}
        lock_execution_branches_for_commercial_change(session, order_run.id, when)
        result = _assess(session, credit_run, order_run, snapshot, population, policy, when)
        result["idempotent_replay"] = False
        return result


def release_reservations_for_cancellation(
    session: Session,
    order: SalesOrder,
    cancellation: SalesOrderCancellation,
) -> None:
    from enterprisesim.commercial.order_models import OrderRun

    cancellation_line = session.get(SalesOrderLine, cancellation.order_line_id)
    if cancellation_line is None:
        raise ValueError("sales order cancellation line is missing")
    runs = session.scalars(select(CreditRun).where(CreditRun.order_run_id == order.run_id)).all()
    for credit_run in runs:
        reservation = session.scalar(select(CreditReservation).where(
            CreditReservation.run_id == credit_run.id, CreditReservation.order_id == order.id))
        if reservation is None or cancellation.event_date < reservation.created_date:
            continue
        balance_tx, balance_gbp, balance_qty = _reservation_balance(
            session, reservation, cancellation.event_date)
        if balance_qty <= 0:
            continue
        current_order_run = session.get(OrderRun, order.run_id)
        if current_order_run is None:
            raise ValueError("sales order run is missing")
        _, population = _order_population(session, current_order_run.name, cancellation.event_date)
        target = population.get(order.id, {"transaction_amount": D(0), "gbp_amount": D(0), "quantity": 0})
        release_tx = balance_tx - target["transaction_amount"]
        release_gbp = balance_gbp - target["gbp_amount"]
        release_qty = balance_qty - target["quantity"]
        if release_tx < 0 or release_gbp < 0 or release_qty < 0:
            raise ValueError("cancellation would increase an active credit reservation")
        if release_tx or release_gbp or release_qty:
            key = f"cancellation:{cancellation.id}"
            exists = session.scalar(select(CreditReservationEvent.id).where(
                CreditReservationEvent.reservation_id == reservation.id,
                CreditReservationEvent.idempotency_key == key))
            if exists is None:
                session.add(CreditReservationEvent(
                    reservation_id=reservation.id, event_date=cancellation.event_date,
                    event_type="release", transaction_amount=release_tx, gbp_amount=release_gbp,
                    quantity=release_qty, idempotency_key=key, reason="order_cancellation",
                ))


def add_manual_override(
    session: Session,
    run_name: str,
    order_reference: str,
    status: str,
    when: date,
    authorized_by: str,
    reason: str,
) -> dict:
    if status not in {"approved", "held", "rejected"} or not authorized_by.strip() or not reason.strip():
        raise ValueError("manual credit override requires a valid decision, authorizer and reason")
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
        if credit_run is None:
            raise ValueError(f"credit run not found: {run_name}")
        lock_execution_branches_for_commercial_change(
            session, credit_run.order_run_id, when,
        )
        order = session.scalar(select(SalesOrder).where(
            SalesOrder.run_id == credit_run.order_run_id, SalesOrder.reference == order_reference,
        ).with_for_update())
        if order is None:
            raise ValueError(f"sales order not found: {order_reference}")
        prior = session.scalar(select(CreditDecision.decision_date).where(
            CreditDecision.run_id == credit_run.id, CreditDecision.order_id == order.id)
            .order_by(CreditDecision.decision_date.desc(), CreditDecision.id.desc()).limit(1))
        if when < order.created_date or when > credit_run.horizon or (prior and when < prior):
            raise ValueError("manual credit override date is outside the order lifecycle")
        override = CreditManualOverride(
            run_id=credit_run.id, order_id=order.id, decision_date=when,
            status=status, authorized_by=authorized_by.strip(), reason=reason.strip(),
        )
        session.add(override)
        session.flush()
        config_policy = CreditPolicy.model_validate_json(credit_run.policy_json)
        snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
        if snapshot is None:
            raise ValueError("credit exposure snapshot is missing")
        order_run_record = session.get(OrderRun, credit_run.order_run_id)
        if order_run_record is None:
            raise ValueError("sales order run is missing")
        order_run = checked_order_run(session, order_run_record.name)
        _, population = _order_population(session, order_run.name, when)
        result = _assess(session, credit_run, order_run, snapshot, population, config_policy, when)
        result["manual_override"] = {"order": order_reference, "status": status,
                                     "authorized_by": authorized_by.strip(), "reason": reason.strip()}
        return result


def reservation_rows(session: Session, run_name: str, as_of: date) -> list[dict]:
    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
    if credit_run is None:
        raise ValueError(f"credit run not found: {run_name}")
    if as_of > credit_run.horizon:
        raise ValueError("as-of date exceeds credit run horizon")
    snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
    if snapshot is None or as_of < snapshot.snapshot_date:
        raise ValueError("credit exposure snapshot is not available on the requested as-of date")
    reservations = session.scalars(select(CreditReservation).where(
        CreditReservation.run_id == credit_run.id).order_by(CreditReservation.id)).all()
    output = []
    for reservation in reservations:
        tx, gbp, quantity = _reservation_balance(session, reservation, as_of)
        if quantity:
            order = session.get(SalesOrder, reservation.order_id)
            output.append({
                "credit_run": run_name, "reservation_id": reservation.id,
                "order_id": reservation.order_id, "order_reference": order.reference,
                "customer_id": reservation.customer_id, "currency": reservation.currency_code,
                "active_quantity": quantity, "active_transaction_amount": tx,
                "active_gbp_amount": gbp,
            })
    return output


def credit_summary(session: Session, run_name: str, as_of: date) -> dict:
    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
    if credit_run is None:
        raise ValueError(f"credit run not found: {run_name}")
    if as_of > credit_run.horizon:
        raise ValueError("as-of date exceeds credit run horizon")
    snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
    if snapshot is None or as_of < snapshot.snapshot_date:
        raise ValueError("credit exposure snapshot is not available on the requested as-of date")
    order_run_record = session.get(OrderRun, credit_run.order_run_id)
    if order_run_record is None:
        raise ValueError("sales order run is missing")
    order_run, population = _order_population(session, order_run_record.name, as_of)
    decisions = session.scalars(select(CreditDecision).where(
        CreditDecision.run_id == credit_run.id, CreditDecision.decision_date <= as_of)
        .order_by(CreditDecision.decision_date, CreditDecision.id)).all()
    latest: dict[int, CreditDecision] = {}
    for decision in decisions:
        latest[decision.order_id] = decision
    statuses = ("approved", "held", "rejected", "pending")
    counts = defaultdict(int)
    values = defaultdict(D)
    reasons = defaultdict(int)
    by_customer: dict[int, dict] = defaultdict(lambda: {
        "order_count": 0, "approved_gbp": D(0), "held_gbp": D(0), "rejected_gbp": D(0),
        "pending_gbp": D(0), "limit_gbp": D(0), "receivables_gbp": D(0), "reservation_gbp": D(0),
    })
    exposure_rows = {row.customer_id: row for row in session.scalars(select(CustomerCreditExposure).where(
        CustomerCreditExposure.snapshot_id == snapshot.id))}
    reservations = reservation_rows(session, run_name, as_of)
    reservation_by_customer: dict[int, Decimal] = defaultdict(D)
    reservation_total = D(0)
    for reservation in reservations:
        reservation_by_customer[reservation["customer_id"]] += reservation["active_gbp_amount"]
        reservation_total += reservation["active_gbp_amount"]
    policy = CreditPolicy.model_validate_json(credit_run.policy_json)
    demand = session.get(CompanySimulationRun, order_run.company_run_id)
    if demand is None:
        raise ValueError("company simulation run is missing")
    profiles = {profile.customer_id: profile for profile in session.scalars(
        select(CustomerProfile).join(Customer).where(Customer.company_id == demand.company_id))}
    customer_names = {customer.id: customer.name for customer in session.scalars(
        select(Customer).where(Customer.company_id == demand.company_id))}
    customer_data: dict[int, dict] = {}
    state_by_customer: dict[int, dict] = {}
    for customer_id, exposure in exposure_rows.items():
        profile = profiles.get(customer_id)
        if profile is None or customer_id not in customer_names:
            raise ValueError("credit customer exposure or profile missing")
        override = _effective_customer_override(policy, profile.code, as_of)
        state = customer_state_at(session, demand.id, customer_id, as_of)
        state_by_customer[customer_id] = state
        risk = (override.risk_classification if override and override.risk_classification
                else state["credit_risk"])
        rule = policy.risk_rules[risk]
        limit = _money(
            override.credit_limit_gbp if override and override.credit_limit_gbp is not None else
            profile.credit_limit * policy.customer_limit_multiplier * rule.credit_limit_multiplier
        )
        receivables = exposure.current_gbp + exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp
        customer = by_customer[customer_id]
        customer["limit_gbp"] = limit
        customer["receivables_gbp"] = receivables
        customer["reservation_gbp"] = reservation_by_customer[customer_id]
        customer_data[customer_id] = {
            "customer_id": customer_id, "customer": customer_names[customer_id],
            "risk_classification": risk, "credit_limit_gbp": limit,
            "receivables_gbp": receivables,
            "current_receivables_gbp": exposure.current_gbp,
            "overdue_1_30_gbp": exposure.overdue_1_30_gbp,
            "overdue_31_plus_gbp": exposure.overdue_31_plus_gbp,
            "overdue_gbp": exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp,
            "overdue_ratio": ((exposure.overdue_1_30_gbp + exposure.overdue_31_plus_gbp) / receivables
                              if receivables else D(0)),
            "max_overdue_days": exposure.max_overdue_days,
            "active_reservations_gbp": reservation_by_customer[customer_id],
        }
    costed_lines = 0
    costed_gbp_value = D(0)
    estimated_cost_surplus = D(0)
    uncosted_lines = 0
    uncosted_gbp_value = D(0)
    review_required_orders: list[dict] = []
    review_required_value = D(0)
    for order_id, data in population.items():
        decision = latest.get(order_id)
        status = decision.status if decision else "pending"
        amount = data["gbp_amount"]
        counts[status] += 1
        values[status] += amount
        customer_id = data["customer_id"]
        customer = by_customer[customer_id]
        if customer_id not in state_by_customer:
            state_by_customer[customer_id] = customer_state_at(session, demand.id, customer_id, as_of)
        state = state_by_customer[customer_id]
        if status == "approved" and (
            state["credit_restricted"] or state["credit_risk"] != profiles[customer_id].risk
        ):
            review_required_value += amount
            review_required_orders.append({
                "order_id": order_id, "order_reference": data["order_reference"],
                "customer_id": customer_id, "reason": (
                    "insolvency_restriction" if state["credit_restricted"] else "credit_risk_deterioration"
                ),
                "outstanding_frozen_gbp": str(amount),
            })
        customer["order_count"] += 1
        customer[f"{status}_gbp"] += amount
        if decision:
            for reason in json.loads(decision.reason_codes_json):
                reasons[reason] += 1
        if status == "approved":
            for row in data["rows"]:
                if row["estimated_standard_cost_gbp"] is None:
                    uncosted_lines += 1
                    uncosted_gbp_value += row["outstanding_frozen_gbp_value"]
                else:
                    costed_lines += 1
                    costed_gbp_value += row["outstanding_frozen_gbp_value"]
                    estimated_cost_surplus += (
                        row["outstanding_frozen_gbp_value"]
                        - row["estimated_standard_cost_gbp"] * row["outstanding_quantity"]
                    )
    for category in statuses:
        values.setdefault(category, D(0))
        counts.setdefault(category, 0)
    eligible = sum(counts.values())
    if eligible != len(population):
        raise ValueError("credit decision categories do not reconcile to eligible orders")
    eligible_value = sum((item["gbp_amount"] for item in population.values()), D(0))
    if sum(values.values(), D(0)) != eligible_value:
        raise ValueError("credit decision values do not reconcile to eligible order value")
    customers = []
    total_exposure = D(0)
    over_limit = []
    for customer_id, details in sorted(customer_data.items(), key=lambda pair: pair[1]["customer"]):
        reservations_value = reservation_by_customer[customer_id]
        exposure_value = details["receivables_gbp"] + reservations_value
        details["exposure_gbp"] = exposure_value
        details["utilisation"] = exposure_value / details["credit_limit_gbp"] if details["credit_limit_gbp"] else None
        details["approved_backlog_gbp"] = by_customer[customer_id]["approved_gbp"]
        details["held_backlog_gbp"] = by_customer[customer_id]["held_gbp"]
        details["rejected_backlog_gbp"] = by_customer[customer_id]["rejected_gbp"]
        details["pending_backlog_gbp"] = by_customer[customer_id]["pending_gbp"]
        total_exposure += exposure_value
        if exposure_value > details["credit_limit_gbp"]:
            over_limit.append(details["customer"])
        customers.append(details)
    concentration = sorted(customers, key=lambda item: item["approved_backlog_gbp"], reverse=True)
    approved_total = values["approved"]
    concentration_top_five = sum((item["approved_backlog_gbp"] for item in concentration[:5]), D(0))
    return {
        "credit_run": run_name, "order_run": order_run.name, "policy": credit_run.policy_name,
        "policy_version": credit_run.policy_version, "snapshot": snapshot.name,
        "snapshot_date": snapshot.snapshot_date.isoformat(), "snapshot_source": snapshot.source,
        "as_of": as_of.isoformat(), "eligible_order_count": eligible,
        "decision_categories": {
            category: {"order_count": counts[category], "outstanding_frozen_gbp": str(values[category])}
            for category in statuses
        },
        "approved_order_count": counts["approved"],
        "approved_backlog_gbp": str(values["approved"]),
        "production_release_eligible_order_count": counts["approved"],
        "production_release_eligible_backlog_gbp": str(values["approved"]),
        "held_backlog_gbp": str(values["held"]),
        "rejected_backlog_gbp": str(values["rejected"]),
        "credit_pending_backlog_gbp": str(values["pending"]),
        "active_credit_reservation_gbp": str(reservation_total),
        "commitments_requiring_review": {
            "order_count": len(review_required_orders),
            "outstanding_frozen_gbp": str(review_required_value),
            "orders": review_required_orders,
        },
        "customer_exposure_gbp": str(total_exposure),
        "customers_exceeding_limit": over_limit,
        "overdue_receivables_gbp": str(sum((item["overdue_gbp"] for item in customers), D(0))),
        "receivables_ageing_gbp": {
            "current": str(sum((item["current_receivables_gbp"] for item in customers), D(0))),
            "overdue_1_30": str(sum((item["overdue_1_30_gbp"] for item in customers), D(0))),
            "overdue_31_plus": str(sum((item["overdue_31_plus_gbp"] for item in customers), D(0))),
        },
        "decision_reason_counts": dict(sorted(reasons.items())),
        "approved_standard_cost_coverage": {
            "supported_line_count": costed_lines,
            "supported_frozen_gbp_value": str(costed_gbp_value),
            "estimated_standard_cost_surplus_gbp": str(estimated_cost_surplus),
            "unsupported_line_count": uncosted_lines,
            "unsupported_frozen_gbp_value": str(uncosted_gbp_value),
        },
        "approved_backlog_customer_top_five_concentration": (
            str(concentration_top_five / approved_total) if approved_total else "0"
        ),
        "customers": [{key: str(value) if isinstance(value, Decimal) else value
                       for key, value in item.items()} for item in customers],
        "interpretation": "Approved backlog and reservations are commitments, not recognised revenue.",
    }


def customer_exposure_report(session: Session, run_name: str, as_of: date) -> dict:
    summary = credit_summary(session, run_name, as_of)
    return {
        "credit_run": run_name, "as_of": as_of.isoformat(),
        "snapshot": summary["snapshot"], "snapshot_date": summary["snapshot_date"],
        "snapshot_source": summary["snapshot_source"],
        "customers": summary["customers"],
    }


def compare_credit_policies(
    session: Session,
    order_run_name: str,
    snapshot_name: str,
    as_of: date,
    policies: list[str] | None = None,
    run_prefix: str = "credit-compare",
    credit_config: CreditConfig | None = None,
) -> dict:
    config = credit_config or load_credit_config()
    policy_names = policies or ["conservative", "balanced", "growth"]
    output = {}
    for name in policy_names:
        credit_run_name = f"{run_prefix}-{name}"
        assess_credit(session, order_run_name, snapshot_name, credit_run_name, name, as_of, config)
        summary = credit_summary(session, credit_run_name, as_of)
        output[name] = {key: value for key, value in summary.items() if key != "customers"}
        session.commit()
    if len({item["eligible_order_count"] for item in output.values()}) > 1:
        raise ValueError("credit policy comparison populations do not reconcile")
    return {
        "order_run": order_run_name, "snapshot": snapshot_name, "as_of": as_of.isoformat(),
        "policies": output,
        "note": "Policy runs are isolated; all GBP exposures use frozen order values and synthetic dated receivables.",
    }


def compare_exposure_profiles(
    session: Session,
    order_run_name: str,
    snapshots: list[str],
    as_of: date,
    policy_name: str = "balanced",
    run_prefix: str = "credit-profile",
    credit_config: CreditConfig | None = None,
) -> dict:
    output = {}
    for snapshot_name in snapshots:
        snapshot = session.scalar(select(CreditExposureSnapshot).where(
            CreditExposureSnapshot.name == snapshot_name))
        if snapshot is None:
            raise ValueError(f"credit exposure snapshot not found: {snapshot_name}")
        health_profile = snapshot.health_profile
        session.commit()
        run_name = f"{run_prefix}-{health_profile}"
        assess_credit(session, order_run_name, snapshot_name, run_name, policy_name, as_of, credit_config)
        summary = credit_summary(session, run_name, as_of)
        output[health_profile] = {key: value for key, value in summary.items() if key != "customers"}
        session.commit()
    return {"order_run": order_run_name, "policy": policy_name, "as_of": as_of.isoformat(),
            "profiles": output, "note": "Profile comparison varies only the synthetic dated exposure allocation."}


def export_credit_decisions(session: Session, run_name: str, as_of: date, path: str) -> int:
    import csv
    from pathlib import Path

    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
    if credit_run is None:
        raise ValueError(f"credit run not found: {run_name}")
    if as_of > credit_run.horizon:
        raise ValueError("as-of date exceeds credit run horizon")
    snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
    if snapshot is None or as_of < snapshot.snapshot_date:
        raise ValueError("credit exposure snapshot is not available on the requested as-of date")
    decisions = session.scalars(select(CreditDecision).where(
        CreditDecision.run_id == credit_run.id, CreditDecision.decision_date <= as_of)
        .order_by(CreditDecision.decision_date, CreditDecision.order_id, CreditDecision.id)).all()
    latest = {}
    for decision in decisions:
        latest[decision.order_id] = decision
    rows = []
    for decision in latest.values():
        order = session.get(SalesOrder, decision.order_id)
        rows.append({
            "credit_run": run_name, "order_id": decision.order_id, "order_reference": order.reference,
            "customer_id": decision.customer_id, "decision_date": decision.decision_date,
            "sequence": decision.sequence, "status": decision.status, "policy_version": decision.policy_version,
            "production_release_eligible": decision.status == "approved",
            "credit_limit_gbp": decision.credit_limit_gbp, "receivables_gbp": decision.receivables_gbp,
            "overdue_gbp": decision.overdue_gbp, "reservations_before_gbp": decision.reservations_before_gbp,
            "exposure_before_gbp": decision.exposure_before_gbp,
            "proposed_additional_gbp": decision.proposed_additional_gbp,
            "exposure_after_approval_gbp": decision.exposure_after_approval_gbp,
            "available_credit_gbp": decision.available_credit_gbp,
            "overdue_ratio": decision.overdue_ratio,
            "max_overdue_days": decision.max_overdue_days,
            "payment_days": decision.payment_days,
            "risk_classification": decision.risk_classification,
            "reason_codes": decision.reason_codes_json,
        })
    fields = list(rows[0]) if rows else [
        "credit_run", "order_id", "order_reference", "customer_id", "decision_date", "sequence",
        "status", "policy_version", "production_release_eligible", "credit_limit_gbp", "receivables_gbp", "overdue_gbp",
        "reservations_before_gbp", "exposure_before_gbp", "proposed_additional_gbp",
        "exposure_after_approval_gbp", "available_credit_gbp", "overdue_ratio", "max_overdue_days",
        "payment_days", "risk_classification", "reason_codes",
    ]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def export_customer_exposures(session: Session, run_name: str, as_of: date, path: str) -> int:
    import csv
    from pathlib import Path

    report = customer_exposure_report(session, run_name, as_of)
    rows = report["customers"]
    fields = list(rows[0]) if rows else [
        "customer_id", "customer", "risk_classification", "credit_limit_gbp", "receivables_gbp",
        "overdue_gbp", "overdue_ratio", "max_overdue_days", "active_reservations_gbp", "exposure_gbp",
        "utilisation", "approved_backlog_gbp", "held_backlog_gbp", "rejected_backlog_gbp", "pending_backlog_gbp",
    ]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def export_credit_reservations(session: Session, run_name: str, as_of: date, path: str) -> int:
    import csv
    from pathlib import Path

    rows = reservation_rows(session, run_name, as_of)
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        fields = ["credit_run", "reservation_id", "order_id", "order_reference", "customer_id",
                  "currency", "active_quantity", "active_transaction_amount", "active_gbp_amount"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def export_credit_events(session: Session, run_name: str, as_of: date, path: str) -> int:
    import csv
    from pathlib import Path

    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
    if credit_run is None:
        raise ValueError(f"credit run not found: {run_name}")
    if as_of > credit_run.horizon:
        raise ValueError("as-of date exceeds credit run horizon")
    snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
    if snapshot is None or as_of < snapshot.snapshot_date:
        raise ValueError("credit exposure snapshot is not available on the requested as-of date")
    reservations = session.scalars(select(CreditReservation).where(
        CreditReservation.run_id == credit_run.id)).all()
    reservation_map = {item.id: item for item in reservations}
    event_rows = session.scalars(select(CreditReservationEvent).where(
        CreditReservationEvent.reservation_id.in_(reservation_map),
        CreditReservationEvent.event_date <= as_of).order_by(
            CreditReservationEvent.event_date, CreditReservationEvent.id)).all() if reservation_map else []
    rows = []
    for event in event_rows:
        reservation = reservation_map[event.reservation_id]
        order = session.get(SalesOrder, reservation.order_id)
        rows.append({
            "credit_run": run_name, "reservation_id": reservation.id, "order_id": reservation.order_id,
            "order_reference": order.reference, "event_date": event.event_date, "event_type": event.event_type,
            "transaction_amount": event.transaction_amount, "gbp_amount": event.gbp_amount,
            "quantity": event.quantity, "idempotency_key": event.idempotency_key, "reason": event.reason,
        })
    fields = ["credit_run", "reservation_id", "order_id", "order_reference", "event_date",
              "event_type", "transaction_amount", "gbp_amount", "quantity", "idempotency_key", "reason"]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def export_credit_overrides(session: Session, run_name: str, as_of: date, path: str) -> int:
    import csv
    from pathlib import Path

    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == run_name))
    if credit_run is None:
        raise ValueError(f"credit run not found: {run_name}")
    if as_of > credit_run.horizon:
        raise ValueError("as-of date exceeds credit run horizon")
    snapshot = session.get(CreditExposureSnapshot, credit_run.snapshot_id)
    if snapshot is None or as_of < snapshot.snapshot_date:
        raise ValueError("credit exposure snapshot is not available on the requested as-of date")
    overrides = session.scalars(select(CreditManualOverride).where(
        CreditManualOverride.run_id == credit_run.id,
        CreditManualOverride.decision_date <= as_of,
    ).order_by(CreditManualOverride.decision_date, CreditManualOverride.id)).all()
    rows = []
    for override in overrides:
        order = session.get(SalesOrder, override.order_id)
        rows.append({
            "credit_run": run_name, "override_id": override.id, "order_id": override.order_id,
            "order_reference": order.reference, "decision_date": override.decision_date,
            "status": override.status, "authorized_by": override.authorized_by,
            "reason": override.reason,
        })
    fields = ["credit_run", "override_id", "order_id", "order_reference", "decision_date",
              "status", "authorized_by", "reason"]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)
