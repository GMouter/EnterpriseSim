"""Time-safe quotation reporting, CSV and paired strategy analysis."""

import csv
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import PurchaseRequest
from enterprisesim.commercial.quotation import checked_quotation_run, decision_rng
from enterprisesim.commercial.quotation_config import QuotationConfig
from enterprisesim.commercial.quotation_models import Quotation, QuotationEvent, QuotationOpportunity
from enterprisesim.manufacturing.models import ProductProfile
from enterprisesim.models import Product, ProductDivision


def as_of(session: Session, name: str, when: date) -> dict:
    run = checked_quotation_run(session, name)
    if when > run.horizon:
        raise ValueError("as-of date exceeds quotation simulation horizon")
    quotes = session.scalars(select(Quotation).where(Quotation.run_id == run.id, Quotation.issue_date <= when)
                             .order_by(Quotation.reference)).all()
    events = {e.quotation_id: e for e in session.scalars(select(QuotationEvent).join(Quotation)
              .where(Quotation.run_id == run.id, QuotationEvent.event_date <= when))}
    opportunities = session.execute(select(QuotationOpportunity, PurchaseRequest).join(
        PurchaseRequest, PurchaseRequest.id == QuotationOpportunity.request_id).where(
        QuotationOpportunity.run_id == run.id, PurchaseRequest.request_date <= when)).all()
    rows = []
    for quote in quotes:
        item = json.loads(quote.snapshot_json)
        event = events.get(quote.id)
        item.update({"quotation": quote.reference, "issue_date": quote.issue_date.isoformat(),
                     "expiry_date": quote.expiry_date.isoformat(), "acceptance_probability": quote.probability,
                     "status": event.status if event else "open",
                     "response_date": event.event_date.isoformat() if event and event.status in {"accepted", "rejected"} else None,
                     "event_date": event.event_date.isoformat() if event else None,
                     "reason": event.reason if event else None,
                     "decision_draw": quote.decision_draw if event and event.status in {"accepted", "rejected"} else None,
                     "response_delay": quote.response_delay if event and event.status in {"accepted", "rejected"} else None})
        rows.append(item)
    return {"run": name, "as_of": when.isoformat(), "horizon": run.horizon.isoformat(), "state": run.state,
            "pricing_hash": run.pricing_hash, "config_version": run.config_version, "config_hash": run.config_hash,
            "unquoted": [{"request": req.reference, "proposal_id": item.proposal_id, "reason": item.reason}
                         for item, req in opportunities], "quotations": rows}


def summary(session: Session, name: str, when: date) -> dict:
    report = as_of(session, name, when)
    groups = {s: {"count": 0, "value_gbp": Decimal(0)} for s in ("open", "accepted", "rejected", "expired", "withdrawn")}
    costed_value = surplus = Decimal(0)
    costed_count = 0
    expected = 0.0
    for row in report["quotations"]:
        group = groups[row["status"]]
        value = Decimal(row["indicative_gbp_total"])
        group["count"] += 1
        group["value_gbp"] += value
        expected += row["acceptance_probability"]
        if row["status"] == "accepted" and row["estimated_standard_cost_gbp"] is not None:
            costed_count += 1
            costed_value += value
            surplus += value - Decimal(row["estimated_standard_cost_gbp"]) * row["quantity"]
    for group in groups.values():
        group["value_gbp"] = str(group["value_gbp"])
    n = len(report["quotations"])
    reasons = defaultdict(int)
    for row in report["unquoted"]:
        reasons[row["reason"]] += 1
    return {"run": name, "as_of": when.isoformat(), "priced_quotations": n, "unquoted": len(report["unquoted"]),
            "unquoted_reasons": dict(reasons),
            "mean_acceptance_probability": expected / n if n else None,
            "realised_acceptance_rate": groups["accepted"]["count"] / n if n else None,
            "statuses": groups, "accepted_costed_count": costed_count, "accepted_costed_value_gbp": str(costed_value),
            "accepted_standard_cost_surplus_gbp": str(surplus)}


def export(session: Session, name: str, when: date, path: str | Path) -> int:
    report = as_of(session, name, when)
    fields = ["quotation", "request_reference", "pricing_run", "proposal_id", "pricing_policy_hash",
              "customer_code", "sku", "region", "issue_date", "expiry_date", "quantity", "currency",
              "offered_unit", "offered_total", "indicative_gbp_total", "estimated_standard_cost_gbp",
              "requested_delivery_date", "lead_days", "market_unit_gbp", "acceptance_probability", "status",
              "event_date", "response_date", "reason", "decision_draw", "response_delay"]
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["quotation_run", *fields], extrasaction="ignore")
        writer.writeheader()
        for row in report["quotations"]:
            writer.writerow({"quotation_run": name, **row})
        for row in report["unquoted"]:
            writer.writerow({"quotation_run": name, "request_reference": row["request"],
                             "proposal_id": row["proposal_id"], "status": "unquoted", "reason": row["reason"]})
    return len(report["quotations"]) + len(report["unquoted"])


def compare_strategies(session: Session, names: list[str], start_seed: int, count: int) -> dict:
    if len(names) < 2 or len(set(names)) != len(names) or count < 30 or count > 10000 or start_seed < 0:
        raise ValueError("comparison requires distinct runs and at least 30 valid paired seeds")
    runs = [checked_quotation_run(session, name) for name in names]
    if len({r.company_run_id for r in runs}) != 1 or len({r.horizon for r in runs}) != 1 or len({r.config_hash for r in runs}) != 1:
        raise ValueError("comparison requires common request dataset, horizon and quotation configuration")
    all_quotes = [session.scalars(select(Quotation).where(Quotation.run_id == run.id)).all() for run in runs]
    populations = [{q.request_id for q in quotes} for quotes in all_quotes]
    if any(p != populations[0] for p in populations[1:]):
        raise ValueError("pricing strategies have different quoted request populations")
    divisions = dict(session.execute(select(ProductProfile.sku, ProductDivision.name).join(
        Product, Product.id == ProductProfile.product_id).join(ProductDivision, ProductDivision.id == Product.division_id)).all())
    output = {}
    for run, quotes in zip(runs, all_quotes):
        config = QuotationConfig.model_validate_json(run.config_json)
        unquoted = session.scalars(select(QuotationOpportunity).where(QuotationOpportunity.run_id == run.id)).all()
        withdrawals = session.scalar(select(QuotationEvent.id).join(Quotation).where(
            Quotation.run_id == run.id, QuotationEvent.status == "withdrawn"))
        if withdrawals is not None:
            raise ValueError("paired strategy comparison does not support withdrawn quotations")
        simulations = []
        sku_totals = defaultdict(float)
        division_totals = defaultdict(float)
        region_totals = defaultdict(float)
        for seed in range(start_seed, start_seed + count):
            outcome = {s: 0.0 for s in ("accepted", "rejected", "expired", "open")}
            accepted_count = cost_count = 0
            costed_value = surplus = 0.0
            for quote in quotes:
                row = json.loads(quote.snapshot_json)
                ref = row["request_reference"]
                draw = float(decision_rng(seed, ref, "decision").random())
                delay = int(decision_rng(seed, ref, "timing").choice(config.response_days_by_size[row["size"]]))
                response = quote.issue_date + timedelta(days=delay)
                if response <= quote.expiry_date and response <= run.horizon:
                    status = "accepted" if draw < quote.probability else "rejected"
                elif quote.expiry_date + timedelta(days=1) <= run.horizon:
                    status = "expired"
                else:
                    status = "open"
                value = float(row["indicative_gbp_total"])
                outcome[status] += value
                if status == "accepted":
                    accepted_count += 1
                    sku_totals[row["sku"]] += row["quantity"] / count
                    division_totals[divisions[row["sku"]]] += value / count
                    region_totals[row["region"]] += value / count
                    if row["estimated_standard_cost_gbp"] is not None:
                        cost_count += 1
                        costed_value += value
                        surplus += value - float(row["estimated_standard_cost_gbp"]) * row["quantity"]
            simulations.append({**outcome, "accepted_count": accepted_count, "costed_count": cost_count,
                                "costed_value": costed_value, "surplus": surplus})
        def stats(key):
            vals = np.array([s[key] for s in simulations])
            return {"mean": float(vals.mean()), "p05": float(np.percentile(vals, 5)),
                    "p50": float(np.percentile(vals, 50)), "p95": float(np.percentile(vals, 95))}
        expected_accepted = expected_accepted_value = expected_surplus = 0.0
        for q in quotes:
            row = json.loads(q.snapshot_json)
            delays = config.response_days_by_size[row["size"]]
            fraction = sum(q.issue_date + timedelta(days=d) <= min(q.expiry_date, run.horizon)
                           for d in delays) / len(delays)
            probability = q.probability * fraction
            expected_accepted += probability
            value = float(row["indicative_gbp_total"])
            expected_accepted_value += probability * value
            if row["estimated_standard_cost_gbp"] is not None:
                expected_surplus += probability * (value - float(row["estimated_standard_cost_gbp"]) * row["quantity"])
        output[run.name] = {"purchase_requests": len(quotes) + len(unquoted), "priced_requests": len(quotes),
                            "quotations_issued": len(quotes), "unquoted": len(unquoted),
                            "mean_acceptance_probability": sum(q.probability for q in quotes) / len(quotes) if quotes else None,
                            "expected_accepted_count_by_horizon": expected_accepted,
                            "expected_accepted_value_gbp_by_horizon": expected_accepted_value,
                            "expected_costed_surplus_gbp_by_horizon": expected_surplus,
                            "realised_acceptance_rate": {k: v / len(quotes) for k, v in stats("accepted_count").items()} if quotes else None,
                            "accepted_value_gbp": stats("accepted"), "rejected_value_gbp": stats("rejected"),
                            "expired_value_gbp": stats("expired"), "open_value_gbp": stats("open"),
                            "accepted_costed_count": stats("costed_count"), "accepted_costed_value_gbp": stats("costed_value"),
                            "accepted_standard_cost_surplus_gbp": stats("surplus"),
                            "mean_accepted_quantity_by_sku": dict(sku_totals),
                            "mean_accepted_value_by_division_gbp": dict(division_totals),
                            "mean_accepted_value_by_region_gbp": dict(region_totals)}
    return {"seeds": count, "start_seed": start_seed, "horizon": runs[0].horizon.isoformat(),
            "note": "Accepted quotation values are not realised sales or revenue.", "strategies": output}
