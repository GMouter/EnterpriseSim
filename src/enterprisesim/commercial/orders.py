"""Accepted-quotation conversion to isolated, unfulfilled sales orders."""

import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.execution_locks import lock_execution_branches_for_commercial_change

from enterprisesim.commercial.demand_models import CompanySimulationRun, PurchaseRequest
from enterprisesim.commercial.order_models import (
    OrderRun,
    SalesOrder,
    SalesOrderCancellation,
    SalesOrderEvent,
    SalesOrderLine,
)
from enterprisesim.commercial.pricing_models import PriceProposal
from enterprisesim.commercial.quotation import checked_quotation_run
from enterprisesim.commercial.quotation_models import Quotation, QuotationEvent, QuotationRun
from enterprisesim.manufacturing.active import digest, resolve
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.models import Company, Customer, Product, ProductDivision

D = Decimal
CENT = D(".01")


def _cancelled_value(total: Decimal, cancelled_quantity: int, ordered_quantity: int) -> Decimal:
    return (total * cancelled_quantity / ordered_quantity).quantize(CENT, rounding=ROUND_HALF_UP)
ORDER_CONFIG_VERSION = "sales-orders-v1"
ORDER_CONFIG_JSON = json.dumps(
    {"version": ORDER_CONFIG_VERSION, "commercial_priority": "normal",
     "credit_status": "pending_approval", "fulfilment_status": "unfulfilled",
     "planned_delivery": "acceptance_date_plus_indicative_lead_days"},
    sort_keys=True, separators=(",", ":"),
)
ORDER_CONFIG_HASH = digest(ORDER_CONFIG_JSON)


def _input_hash(session: Session, quote_run, cutoff: date) -> str:
    accepted = session.execute(
        select(Quotation, QuotationEvent).join(
            QuotationEvent, QuotationEvent.quotation_id == Quotation.id
        ).where(Quotation.run_id == quote_run.id, QuotationEvent.status == "accepted",
                QuotationEvent.event_date <= cutoff).order_by(QuotationEvent.event_date, Quotation.id)
    ).all()
    return digest(json.dumps(
        {"quotation_run_id": quote_run.id, "pricing_hash": quote_run.pricing_hash,
         "quotation_config_hash": quote_run.config_hash, "company_run_id": quote_run.company_run_id,
         "horizon": quote_run.horizon.isoformat(), "cutoff": cutoff.isoformat(),
         "accepted": [[quote.id, quote.proposal_id, quote.request_id, quote.snapshot_json,
                       quote.issue_date.isoformat(), quote.expiry_date.isoformat(),
                       event.event_date.isoformat(), event.status, event.reason]
                      for quote, event in accepted]},
        sort_keys=True, separators=(",", ":")))


def checked_order_run(session: Session, name: str) -> OrderRun:
    run = session.scalar(select(OrderRun).where(OrderRun.name == name))
    if run is None:
        raise ValueError(f"sales order run not found: {name}")
    quote_source = session.get(QuotationRun, run.quotation_run_id)
    if quote_source is None:
        raise ValueError("sales order quotation run is missing")
    quote_run = checked_quotation_run(session, quote_source.name)
    if (run.input_hash != _input_hash(session, quote_run, run.created_through) or run.config_hash != ORDER_CONFIG_HASH
            or run.config_json != ORDER_CONFIG_JSON):
        raise ValueError("sales order input or configuration fingerprint changed")
    demand = session.get(CompanySimulationRun, run.company_run_id)
    if demand is None:
        raise ValueError("sales order company run is missing")
    company = session.get(Company, demand.company_id)
    if company is None:
        raise ValueError("sales order company is missing")
    revision, _ = resolve(session, company.name)
    if revision.id != demand.manufacturing_revision_id or revision.digest != run.manufacturing_hash:
        raise ValueError("sales order manufacturing configuration is incompatible")
    return run


def generate_orders(session: Session, quotation_run_name: str, run_name: str, created_through: date) -> dict:
    if not run_name.strip() or len(run_name) > 100:
        raise ValueError("invalid sales order run name")
    with session.begin():
        quote_run = checked_quotation_run(session, quotation_run_name)
        if created_through > quote_run.horizon:
            raise ValueError("order creation cutoff exceeds quotation horizon")
        accepted = session.execute(
            select(Quotation, QuotationEvent).join(
                QuotationEvent, QuotationEvent.quotation_id == Quotation.id
            ).where(Quotation.run_id == quote_run.id, QuotationEvent.status == "accepted",
                    QuotationEvent.event_date <= created_through)
            .order_by(QuotationEvent.event_date, Quotation.reference)
        ).all()
        demand = session.get(CompanySimulationRun, quote_run.company_run_id)
        if demand is None:
            raise ValueError("quotation company run is missing")
        company = session.get(Company, demand.company_id)
        if company is None:
            raise ValueError("quotation company is missing")
        revision, _ = resolve(session, company.name)
        if revision.id != demand.manufacturing_revision_id:
            raise ValueError("active manufacturing revision differs from quotation dataset")
        input_hash = _input_hash(session, quote_run, created_through)
        existing = session.scalar(select(OrderRun).where(OrderRun.name == run_name))
        if existing is not None:
            if (existing.quotation_run_id != quote_run.id or existing.created_through != created_through
                    or existing.input_hash != input_hash or existing.config_hash != ORDER_CONFIG_HASH):
                raise ValueError("sales order run name already exists with different inputs")
            orders = session.scalars(select(SalesOrder).where(SalesOrder.run_id == existing.id)).all()
            if {order.quotation_id for order in orders} != {quote.id for quote, _ in accepted}:
                raise ValueError("existing order run does not reconcile to eligible accepted quotations")
            return {"run": run_name, "quotation_run": quotation_run_name, "cutoff": created_through.isoformat(),
                    "eligible_accepted_quotations": len(accepted), "created_orders": len(orders),
                    "frozen_gbp_order_value": str(sum((order.frozen_gbp_total for order in orders), D(0))),
                    "idempotent_replay": True}
        order_run = OrderRun(
            name=run_name, quotation_run_id=quote_run.id, company_run_id=demand.id,
            created_through=created_through, horizon=quote_run.horizon,
            config_version=ORDER_CONFIG_VERSION, config_hash=ORDER_CONFIG_HASH,
            config_json=ORDER_CONFIG_JSON, input_hash=input_hash,
            manufacturing_hash=revision.digest, state="generated",
        )
        session.add(order_run)
        session.flush()
        created_value = D(0)
        for quote, acceptance in accepted:
            snapshot = json.loads(quote.snapshot_json)
            proposal = session.get(PriceProposal, quote.proposal_id)
            request = session.get(PurchaseRequest, quote.request_id)
            profile = session.get(ProductProfile, quote.product_id)
            customer = session.get(Customer, quote.customer_id)
            customer_profile = session.get(CustomerProfile, quote.customer_id)
            if any(value is None for value in (proposal, request, profile, customer, customer_profile)):
                raise ValueError(f"quotation master data is incomplete: {quote.reference}")
            priced = json.loads(proposal.result_json)
            if (proposal.id != snapshot["proposal_id"] or proposal.request_id != request.id
                    or priced["request"] != request.reference or priced["quantity"] != request.quantity
                    or request.quantity != snapshot["quantity"]
                    or priced["currency"] != snapshot["currency"]
                    or priced["transaction_unit"] != snapshot["offered_unit"]
                    or priced["transaction_total"] != snapshot["offered_total"]
                    or priced["indicative_gbp_total"] != snapshot["indicative_gbp_total"]
                    or priced["adjusted_standard_cost_gbp"] != snapshot["estimated_standard_cost_gbp"]):
                raise ValueError(f"quotation does not match its frozen pricing proposal: {quote.reference}")
            if acceptance.event_date < quote.issue_date or acceptance.event_date > quote.expiry_date:
                raise ValueError(f"invalid acceptance date on quotation: {quote.reference}")
            fx_rate = D(priced["fx_rate_quote_per_gbp"])
            if fx_rate <= 0 or priced["fx_observation_date"] > acceptance.event_date.isoformat():
                raise ValueError(f"quotation FX data is inconsistent: {quote.reference}")
            facility_id = profile.facility_id
            order = SalesOrder(
                run_id=order_run.id, quotation_id=quote.id, quotation_run_id=quote_run.id,
                company_run_id=demand.id, customer_id=quote.customer_id,
                reference=f"SO-{quote.reference}", created_date=acceptance.event_date,
                currency_code=priced["currency"], transaction_total=D(priced["transaction_total"]),
                frozen_gbp_total=D(priced["indicative_gbp_total"]), original_fx_rate=fx_rate,
                fx_observation_date=date.fromisoformat(priced["fx_observation_date"]),
                payment_days=customer_profile.payment_days, commercial_priority="normal",
                commercial_status="open", credit_status="pending_approval",
                fulfilment_status="unfulfilled", initial_credit_status="pending_approval",
            )
            session.add(order)
            session.flush()
            transaction_unit = D(priced["transaction_unit"])
            gbp_unit = D(priced["gbp_equivalent_unit"])
            requested_date = date.fromisoformat(snapshot["requested_delivery_date"])
            session.add(SalesOrderLine(
                order_id=order.id, quotation_id=quote.id, proposal_id=proposal.id, request_id=request.id,
                product_id=quote.product_id, facility_id=facility_id, sku=profile.sku, unit=profile.unit,
                ordered_quantity=request.quantity, transaction_unit_price=transaction_unit,
                transaction_total=D(priced["transaction_total"]), frozen_gbp_unit_price=gbp_unit,
                frozen_gbp_total=D(priced["indicative_gbp_total"]),
                estimated_standard_cost_gbp=(None if priced["adjusted_standard_cost_gbp"] is None
                                              else D(priced["adjusted_standard_cost_gbp"])),
                requested_delivery_date=requested_date,
                indicative_planned_delivery_date=acceptance.event_date + timedelta(days=int(snapshot["lead_days"])),
                customer_region=customer_profile.region, product_type=profile.product_type,
            ))
            created_value += D(priced["indicative_gbp_total"])
        session.flush()
        return {"run": run_name, "quotation_run": quotation_run_name, "cutoff": created_through.isoformat(),
                "eligible_accepted_quotations": len(accepted), "created_orders": len(accepted),
                "frozen_gbp_order_value": str(created_value)}


def cancel_order_line(session: Session, run_name: str, order_reference: str, sku: str,
                      when: date, quantity: int, reason: str) -> None:
    if quantity <= 0 or not reason.strip():
        raise ValueError("cancellation quantity must be positive and reason is required")
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = checked_order_run(session, run_name)
        if when > run.horizon:
            raise ValueError("cancellation date exceeds order run horizon")
        lock_execution_branches_for_commercial_change(session, run.id, when)
        order = session.scalar(select(SalesOrder).where(
            SalesOrder.run_id == run.id, SalesOrder.reference == order_reference,
        ).with_for_update())
        if order is None:
            raise ValueError("sales order not found")
        if when < order.created_date:
            raise ValueError("cancellation precedes order creation")
        line = session.scalar(select(SalesOrderLine).where(
            SalesOrderLine.order_id == order.id, SalesOrderLine.sku == sku).with_for_update())
        if line is None:
            raise ValueError("sales order line not found")
        previous = session.scalar(select(SalesOrderCancellation).join(SalesOrderLine).where(
            SalesOrderLine.order_id == order.id).order_by(
                SalesOrderCancellation.event_date.desc(), SalesOrderCancellation.id.desc()).limit(1))
        if previous is not None and when < previous.event_date:
            raise ValueError("cancellation events must be entered chronologically")
        cancelled = sum(session.scalars(select(SalesOrderCancellation.quantity).where(
            SalesOrderCancellation.order_line_id == line.id,
            SalesOrderCancellation.event_date <= when)), 0)
        outstanding = line.ordered_quantity - cancelled
        if quantity > outstanding:
            raise ValueError("cancellation exceeds outstanding order quantity")
        cancellation = SalesOrderCancellation(order_line_id=line.id, event_date=when,
                                              quantity=quantity, reason=reason)
        session.add(cancellation)
        line_items = session.scalars(select(SalesOrderLine).where(SalesOrderLine.order_id == order.id)).all()
        remaining = 0
        for item in line_items:
            cancelled_units = sum(session.scalars(select(SalesOrderCancellation.quantity).where(
                SalesOrderCancellation.order_line_id == item.id,
                SalesOrderCancellation.event_date <= when)), 0)
            if item.id == line.id:
                cancelled_units += quantity
            remaining += item.ordered_quantity - cancelled_units
        order.commercial_status = "cancelled" if remaining == 0 else "open"
        session.flush()
        from enterprisesim.commercial.credit import release_reservations_for_cancellation

        release_reservations_for_cancellation(session, order, cancellation)


def set_credit_status(session: Session, run_name: str, order_reference: str,
                      status: str, when: date, reason: str) -> None:
    if status not in {"pending_approval", "released", "on_hold"} or not reason.strip():
        raise ValueError("invalid credit status or reason")
    with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = checked_order_run(session, run_name)
        lock_execution_branches_for_commercial_change(session, run.id, when)
        order = session.scalar(select(SalesOrder).where(
            SalesOrder.run_id == run.id, SalesOrder.reference == order_reference,
        ).with_for_update())
        if order is None:
            raise ValueError("sales order not found")
        if when < order.created_date or when > run.horizon:
            raise ValueError("credit event date is outside the order lifecycle")
        prior = session.scalar(select(SalesOrderEvent).where(
            SalesOrderEvent.order_id == order.id).order_by(
                SalesOrderEvent.event_date.desc(), SalesOrderEvent.id.desc()).limit(1))
        if prior is not None and when < prior.event_date:
            raise ValueError("order events must be entered chronologically")
        current = prior.value if prior is not None else order.initial_credit_status
        allowed = {"pending_approval": {"released", "on_hold"},
                   "released": {"on_hold", "pending_approval"},
                   "on_hold": {"released", "pending_approval"}}
        if status not in allowed[current]:
            raise ValueError(f"invalid credit transition: {current} to {status}")
        session.add(SalesOrderEvent(order_id=order.id, event_date=when,
                                    event_type="credit_status", value=status, reason=reason))
        order.credit_status = status


def order_rows(session: Session, name: str, when: date) -> tuple[OrderRun, list[dict]]:
    run = checked_order_run(session, name)
    if when > run.horizon:
        raise ValueError("as-of date exceeds sales order run horizon")
    orders = session.scalars(select(SalesOrder).where(
        SalesOrder.run_id == run.id, SalesOrder.created_date <= when).order_by(SalesOrder.reference)).all()
    lines_by_order = defaultdict(list)
    state_by_order = {}
    cancelled_by_line = defaultdict(int)
    if orders:
        lines = session.execute(select(SalesOrderLine, ProductDivision).join(
            SalesOrder, SalesOrder.id == SalesOrderLine.order_id).join(
            Product, Product.id == SalesOrderLine.product_id).join(
            ProductDivision, ProductDivision.id == Product.division_id).where(
            SalesOrder.run_id == run.id, SalesOrder.created_date <= when
        ).order_by(SalesOrderLine.id)).all()
        for line, division in lines:
            lines_by_order[line.order_id].append((line, division))
        events = session.scalars(select(SalesOrderEvent).join(
            SalesOrder, SalesOrder.id == SalesOrderEvent.order_id).where(
            SalesOrder.run_id == run.id, SalesOrder.created_date <= when,
            SalesOrderEvent.event_date <= when
        ).order_by(SalesOrderEvent.event_date, SalesOrderEvent.id)).all()
        for event in events:
            state_by_order[event.order_id] = event.value
        cancellations = session.scalars(select(SalesOrderCancellation).join(
            SalesOrderLine, SalesOrderLine.id == SalesOrderCancellation.order_line_id).join(
            SalesOrder, SalesOrder.id == SalesOrderLine.order_id).where(
            SalesOrder.run_id == run.id, SalesOrder.created_date <= when,
            SalesOrderCancellation.event_date <= when
        ).order_by(SalesOrderCancellation.event_date, SalesOrderCancellation.id)).all()
        for cancellation in cancellations:
            cancelled_by_line[cancellation.order_line_id] += cancellation.quantity
    rows = []
    for order in orders:
        credit_status = state_by_order.get(order.id, order.initial_credit_status)
        for line, division in lines_by_order[order.id]:
            cancelled = cancelled_by_line[line.id]
            outstanding = line.ordered_quantity - cancelled
            if outstanding < 0:
                raise ValueError(f"order quantity invariant violated: {order.reference}")
            cancelled_transaction_value = _cancelled_value(
                line.transaction_total, cancelled, line.ordered_quantity)
            cancelled_gbp_value = _cancelled_value(
                line.frozen_gbp_total, cancelled, line.ordered_quantity)
            rows.append({
                "order_id": order.id, "order": order.reference, "quotation_id": line.quotation_id,
                "proposal_id": line.proposal_id, "request_id": line.request_id,
                "customer_id": order.customer_id, "customer": session.get(Customer, order.customer_id).name,
                "sku": line.sku, "product_id": line.product_id, "division_id": division.id,
                "division": division.name,
                "region": line.customer_region, "facility_id": line.facility_id,
                "product_type": line.product_type, "unit": line.unit,
                "created_date": order.created_date, "currency": order.currency_code,
                "original_fx_rate": order.original_fx_rate,
                "fx_observation_date": order.fx_observation_date,
                "ordered_quantity": line.ordered_quantity, "cancelled_quantity": cancelled,
                "fulfilled_quantity": 0, "outstanding_quantity": outstanding,
                "transaction_unit_price": line.transaction_unit_price,
                "transaction_total": line.transaction_total,
                "frozen_gbp_unit_price": line.frozen_gbp_unit_price,
                "frozen_gbp_total": line.frozen_gbp_total,
                "cancelled_transaction_value": cancelled_transaction_value,
                "cancelled_frozen_gbp_value": cancelled_gbp_value,
                "outstanding_transaction_value": line.transaction_total - cancelled_transaction_value,
                "outstanding_frozen_gbp_value": line.frozen_gbp_total - cancelled_gbp_value,
                "estimated_standard_cost_gbp": line.estimated_standard_cost_gbp,
                "requested_delivery_date": line.requested_delivery_date,
                "indicative_planned_delivery_date": line.indicative_planned_delivery_date,
                "credit_status": credit_status,
                "commercial_status": "cancelled" if cancelled == line.ordered_quantity else "open",
                "fulfilment_status": "unfulfilled",
                "age_days": (when - order.created_date).days,
                "past_requested_date": outstanding > 0 and line.requested_delivery_date < when,
                "past_indicative_date": outstanding > 0 and line.indicative_planned_delivery_date < when,
                "payment_days": order.payment_days, "priority": order.commercial_priority,
            })
    order_status = {}
    for row in rows:
        order_status.setdefault(row["order_id"], []).append(row)
    for order_id, order_lines in order_status.items():
        commercial_status = ("cancelled" if all(item["outstanding_quantity"] == 0 for item in order_lines)
                             else "open")
        for item in order_lines:
            item["commercial_status"] = commercial_status
    return run, rows
