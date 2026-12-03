"""As-of commercial-event exports and paired scenario impact reports."""

import csv
import json
import calendar
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit import credit_summary
from enterprisesim.commercial.demand_models import CompanySimulationRun, ExpectedDemand, PurchaseRequest
from enterprisesim.commercial.demand_reports import checked_run
from enterprisesim.commercial.event_models import CommercialEvent, CommercialEventRun, ContractDemand
from enterprisesim.commercial.events import customer_state_at, event_rows
from enterprisesim.commercial.order_models import OrderRun, SalesOrder
from enterprisesim.commercial.order_reports import backlog_summary
from enterprisesim.commercial.orders import order_rows
from enterprisesim.commercial.quotation_models import QuotationRun
from enterprisesim.commercial.quotation_reports import summary as quotation_summary
from enterprisesim.commercial.credit_models import CreditRun
from enterprisesim.commercial.pricing_models import PricingRun
from enterprisesim.manufacturing.models import ProductProfile

D = Decimal


def export_events(session: Session, company_run_name: str, as_of: date, path: str | Path) -> int:
    report = event_rows(session, company_run_name, as_of)
    fields = [
        "company_run", "event_id", "event_type", "customer_id", "customer",
        "product_id", "region", "effective_date", "end_date", "severity",
        "parameters", "reason_code", "source", "config_version", "config_hash",
    ]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for event in report["events"]:
            writer.writerow({
                "company_run": company_run_name,
                **event,
                "parameters": json.dumps(event["parameters"], sort_keys=True, separators=(",", ":")),
                "config_version": report.get("config_version"),
                "config_hash": report.get("config_hash"),
            })
    return len(report["events"])


def _demand_metrics(session: Session, run_name: str, as_of: date) -> dict:
    run = checked_run(session, run_name)
    if as_of > run.end_date:
        raise ValueError("as-of date exceeds company simulation horizon")
    through_month = as_of.replace(day=1)
    expected_rows = session.scalars(select(ExpectedDemand).where(
        ExpectedDemand.run_id == run.id, ExpectedDemand.month <= through_month)).all()
    contract_rows = session.execute(
        select(ContractDemand.expected_quantity, ProductProfile.selling_price)
        .join(ProductProfile, ProductProfile.product_id == ContractDemand.product_id)
        .where(ContractDemand.company_run_id == run.id, ContractDemand.month <= through_month)
    ).all()
    requests = session.scalars(select(PurchaseRequest).where(
        PurchaseRequest.run_id == run.id, PurchaseRequest.request_date <= as_of)).all()
    return {
        "expected_quantity": sum(item.expected_quantity for item in expected_rows) +
        sum(item[0] for item in contract_rows),
        "expected_reference_value_gbp": sum(
            item.expected_quantity * float(item.reference_price) for item in expected_rows
        ) + sum(quantity * float(price) for quantity, price in contract_rows),
        "requested_quantity": sum(item.quantity for item in requests),
        "purchase_request_count": len(requests),
        "requested_reference_value_gbp": str(sum((item.reference_value for item in requests), D(0))),
    }


def _scenario_metrics(
    session: Session,
    demand_name: str,
    quotation_name: str,
    order_name: str,
    credit_name: str,
    as_of: date,
) -> dict:
    demand_run = checked_run(session, demand_name)
    quotation_run = session.scalar(select(QuotationRun).where(QuotationRun.name == quotation_name))
    order_run = session.scalar(select(OrderRun).where(OrderRun.name == order_name))
    credit_run = session.scalar(select(CreditRun).where(CreditRun.name == credit_name))
    if quotation_run is None or order_run is None or credit_run is None:
        raise ValueError("event comparison quotation, order or credit run is missing")
    if quotation_run.company_run_id != demand_run.id or order_run.company_run_id != demand_run.id:
        raise ValueError("event comparison downstream runs do not match their demand run")
    if credit_run.order_run_id != order_run.id:
        raise ValueError("event comparison credit run does not match its order run")
    demand = _demand_metrics(session, demand_name, as_of)
    quotations = quotation_summary(session, quotation_name, as_of)
    accepted = quotations["statuses"]["accepted"]
    backlog = backlog_summary(session, order_name, as_of)
    credit = credit_summary(session, credit_name, as_of)
    order_count = session.scalar(select(func.count(SalesOrder.id)).where(
        SalesOrder.run_id == order_run.id, SalesOrder.created_date <= as_of))
    _, lines = order_rows(session, order_name, as_of)
    event_report = event_rows(session, demand_name, as_of)
    material_events = [
        item for item in event_report["events"]
        if item["event_type"] in {
            "customer_loss", "customer_contraction", "contract_cancellation",
            "credit_deterioration", "customer_insolvency", "competitive_pressure",
        }
    ]
    affected: dict[tuple[int, str], dict] = {}
    for line in lines:
        if line["outstanding_quantity"] <= 0:
            continue
        for event in material_events:
            affects_customer = (
                event["customer_id"] == line["customer_id"]
                and (event["product_id"] is None or event["product_id"] == line["product_id"])
            )
            affects_region = event["region"] == line["region"] and event["customer_id"] is None
            if (affects_customer or affects_region) and line["created_date"].isoformat() <= event["effective_date"]:
                key = (line["order_id"], event["event_id"])
                affected[key] = {
                    "order_id": line["order_id"], "order_reference": line["order"],
                    "customer_id": line["customer_id"], "event_id": event["event_id"],
                    "event_type": event["event_type"],
                    "outstanding_frozen_gbp": str(line["outstanding_frozen_gbp_value"]),
                    "automatic_cancellation": False,
                }
    affected_value = sum(
        (D(item["outstanding_frozen_gbp"]) for item in affected.values()), D(0))
    return {
        **demand,
        "priced_quotation_count": quotations["priced_quotations"],
        "accepted_quotation_count": accepted["count"],
        "accepted_quotation_value_gbp": accepted["value_gbp"],
        "mean_acceptance_probability": quotations["mean_acceptance_probability"],
        "order_count": order_count or 0,
        "order_lines": backlog["order_lines"],
        "order_intake_frozen_gbp": backlog["gross_order_intake_frozen_gbp"],
        "credit_approved_backlog_gbp": credit["approved_backlog_gbp"],
        "credit_held_backlog_gbp": credit["held_backlog_gbp"],
        "credit_rejected_backlog_gbp": credit["rejected_backlog_gbp"],
        "credit_approved_top_five_concentration": credit["approved_backlog_customer_top_five_concentration"],
        "commitments_requiring_review": credit["commitments_requiring_review"],
        "existing_commitments_affected_by_events": list(affected.values()),
        "existing_commitments_affected_count": len(affected),
        "existing_commitments_affected_gbp": str(affected_value),
        "active_credit_reservations_gbp": credit["active_credit_reservation_gbp"],
        "overdue_exposure_gbp": credit["overdue_receivables_gbp"],
        "customers_exceeding_credit_limit_count": len(credit["customers_exceeding_limit"]),
        "credit_decision_reason_counts": credit["decision_reason_counts"],
        "approved_standard_cost_surplus_gbp": credit["approved_standard_cost_coverage"][
            "estimated_standard_cost_surplus_gbp"],
    }


def compare_event_scenarios(
    session: Session,
    baseline_demand: str,
    event_demand: str,
    baseline_quotation: str,
    event_quotation: str,
    baseline_order: str,
    event_order: str,
    baseline_credit: str,
    event_credit: str,
    as_of: date,
) -> dict:
    baseline_run = checked_run(session, baseline_demand)
    event_run = checked_run(session, event_demand)
    if as_of.day != calendar.monthrange(as_of.year, as_of.month)[1]:
        raise ValueError("commercial event impact comparisons require a completed month-end")
    shared = (
        baseline_run.economic_hash == event_run.economic_hash
        and baseline_run.master_hash == event_run.master_hash
        and baseline_run.configuration_json == event_run.configuration_json
        and baseline_run.seed == event_run.seed
        and baseline_run.start_date == event_run.start_date
        and baseline_run.end_date == event_run.end_date
    )
    if not shared:
        raise ValueError("event comparison requires a matched economic path, demand configuration and seed")
    baseline = _scenario_metrics(
        session, baseline_demand, baseline_quotation, baseline_order, baseline_credit, as_of)
    scenario = _scenario_metrics(
        session, event_demand, event_quotation, event_order, event_credit, as_of)
    quote_runs = [session.scalar(select(QuotationRun).where(
        QuotationRun.name == name)) for name in (baseline_quotation, event_quotation)]
    if any(item is None for item in quote_runs):
        raise ValueError("event comparison quotation run is missing")
    left_quote, right_quote = quote_runs
    left_pricing = session.get(PricingRun, left_quote.pricing_run_id)
    right_pricing = session.get(PricingRun, right_quote.pricing_run_id)
    if (left_quote.seed != right_quote.seed or left_quote.config_hash != right_quote.config_hash
            or left_pricing is None or right_pricing is None
            or left_pricing.config_hash != right_pricing.config_hash):
        raise ValueError("event comparison requires paired conversion seeds and common pricing/quotation policies")
    left_population = set(session.scalars(select(PurchaseRequest.reference).where(
        PurchaseRequest.run_id == baseline_run.id)).all())
    right_population = set(session.scalars(select(PurchaseRequest.reference).where(
        PurchaseRequest.run_id == event_run.id)).all())
    common_requests = left_population & right_population
    credit_runs = [session.scalar(select(CreditRun).where(
        CreditRun.name == name)) for name in (baseline_credit, event_credit)]
    if any(item is None for item in credit_runs):
        raise ValueError("event comparison credit run is missing")
    if (credit_runs[0].policy_hash != credit_runs[1].policy_hash
            or credit_runs[0].snapshot_id != credit_runs[1].snapshot_id):
        raise ValueError("event comparison requires a common credit policy and exposure snapshot")
    deltas: dict[str, object] = {}
    for key in baseline:
        left, right = baseline[key], scenario[key]
        if key == "commitments_requiring_review":
            deltas[key] = {
                "order_count": right["order_count"] - left["order_count"],
                "outstanding_frozen_gbp": str(
                    D(right["outstanding_frozen_gbp"]) - D(left["outstanding_frozen_gbp"])),
            }
        elif key == "credit_decision_reason_counts":
            reasons = set(left) | set(right)
            deltas[key] = {reason: right.get(reason, 0) - left.get(reason, 0)
                           for reason in sorted(reasons)}
        elif key == "existing_commitments_affected_by_events":
            deltas[key] = {
                "baseline_count": len(left),
                "event_count": len(right),
                "baseline_frozen_gbp": str(sum(
                    (D(item["outstanding_frozen_gbp"]) for item in left), D(0))),
                "event_frozen_gbp": str(sum(
                    (D(item["outstanding_frozen_gbp"]) for item in right), D(0))),
            }
        elif isinstance(left, (int, float)) and isinstance(right, (int, float)):
            deltas[key] = right - left
        elif key.endswith("_gbp"):
            deltas[key] = str(D(right) - D(left))
        elif key == "credit_approved_top_five_concentration":
            deltas[key] = str(D(right) - D(left))
        else:
            deltas[key] = None

    events = event_rows(session, event_demand, as_of)
    run = session.scalar(select(CompanySimulationRun).where(CompanySimulationRun.id == event_run.id))
    event_run_row = session.scalar(select(CommercialEventRun).where(
        CommercialEventRun.company_run_id == event_run.id))
    evidence = []
    if event_run_row is not None:
        event_records = session.scalars(select(CommercialEvent).where(
            CommercialEvent.event_run_id == event_run_row.id,
            CommercialEvent.effective_date <= as_of,
        ).order_by(CommercialEvent.effective_date, CommercialEvent.event_key)).all()
        for event in event_records:
            state = (customer_state_at(session, run.id, event.customer_id, as_of)
                     if event.customer_id is not None else None)
            contract_qty = D(0)
            if event.event_type == "major_contract_award":
                contract_qty = D(str(session.scalar(select(func.sum(ContractDemand.expected_quantity)).where(
                    ContractDemand.company_run_id == run.id, ContractDemand.event_id == event.id)) or 0))
            evidence.append({
                "event_id": event.event_key, "event_type": event.event_type,
                "effective_date": event.effective_date.isoformat(),
                "customer_id": event.customer_id, "product_id": event.product_id,
                "state_as_of": ({key: str(value) for key, value in state.items()} if state else None),
                "contract_expected_quantity_to_date": str(contract_qty),
            })
    return {
        "as_of": as_of.isoformat(), "matched_economic_and_random_inputs": True,
        "paired_request_reference_count": len(common_requests),
        "baseline_only_request_count": len(left_population - right_population),
        "event_only_request_count": len(right_population - left_population),
        "baseline": {"demand_run": baseline_demand, **baseline},
        "event_scenario": {"demand_run": event_demand, **scenario},
        "delta_event_minus_baseline": deltas,
        "event_evidence": evidence,
        "events": events["events"],
        "interpretation": (
            "Accepted quotations, order intake and credit-approved backlog are commercial commitments, "
            "not recognised revenue. Event effects use only effective-dated state."
        ),
    }
