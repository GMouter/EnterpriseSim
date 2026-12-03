"""Pricing proposal summaries, export, and controlled demand sensitivity."""

import csv
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand import REGION_VARIABLE, economic_path, reference_profiles
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.pricing import capture_inputs
from enterprisesim.commercial.pricing_models import PricingRun, PriceProposal
from enterprisesim.manufacturing.active import digest
from enterprisesim.manufacturing.models import ProductProfile
from enterprisesim.models import Product, ProductDivision


def results(session: Session, name: str):
    run = session.scalar(select(PricingRun).where(PricingRun.name == name))
    if run is None:
        raise ValueError(f"pricing run not found: {name}")
    demand = session.get(CompanySimulationRun, run.demand_run_id)
    if digest(run.config_json) != run.config_hash or capture_inputs(session, demand.name)[-1] != run.input_hash:
        raise ValueError("pricing input or configuration fingerprint changed")
    return run, [json.loads(p.result_json) for p in session.scalars(
        select(PriceProposal).where(PriceProposal.pricing_run_id == run.id).order_by(PriceProposal.request_id))]


def report(session: Session, name: str, dimension: str = "all") -> list[dict]:
    if dimension not in {"all", "product", "division", "region", "currency"}:
        raise ValueError("invalid pricing report dimension")
    _, rows = results(session, name)
    divisions = dict(session.execute(select(ProductProfile.sku, ProductDivision.name)
                                     .join(Product, Product.id == ProductProfile.product_id)
                                     .join(ProductDivision, ProductDivision.id == Product.division_id)).all())
    groups = {}
    for row in rows:
        key = {"all": "all", "product": row["sku"], "division": divisions[row["sku"]],
               "region": row["region"], "currency": row["currency"]}[dimension]
        group = groups.setdefault(key, {"group": key, "requests": 0, "priced_requests": 0, "unpriced_requests": 0,
                                        "margin_exceptions": 0, "margin_unavailable": 0, "proposed_gbp": Decimal(0),
                                        "priced_reference_gbp": Decimal(0), "discount_gbp": Decimal(0),
                                        "costed_gbp": Decimal(0), "estimated_cost_gbp": Decimal(0)})
        group["requests"] += 1
        group["margin_exceptions"] += row["margin_status"] == "below_minimum"
        group["margin_unavailable"] += row["margin_status"] == "unavailable"
        if row["indicative_gbp_total"] is None:
            group["unpriced_requests"] += 1
            continue
        group["priced_requests"] += 1
        qty = row["quantity"]
        total = Decimal(row["indicative_gbp_total"])
        group["proposed_gbp"] += total
        group["priced_reference_gbp"] += Decimal(row["reference_unit_gbp"]) * qty
        group["discount_gbp"] += Decimal(row["gross_list_gbp"]) * (Decimal(row["customer_discount"]) + Decimal(row["volume_discount"])) * qty
        if row["adjusted_standard_cost_gbp"] is not None:
            group["costed_gbp"] += total
            group["estimated_cost_gbp"] += Decimal(row["adjusted_standard_cost_gbp"]) * qty
    for group in groups.values():
        group["weighted_net_change"] = ((group["proposed_gbp"] / group["priced_reference_gbp"] - 1)
                                        if group["priced_reference_gbp"] else None)
        group["weighted_costed_margin"] = ((group["costed_gbp"] - group["estimated_cost_gbp"]) / group["costed_gbp"]
                                            if group["costed_gbp"] else None)
        for key, value in group.items():
            if isinstance(value, Decimal):
                group[key] = str(value)
    return [groups[key] for key in sorted(groups)]


def export(session: Session, name: str, path: str | Path) -> int:
    _, rows = results(session, name)
    if not rows:
        raise ValueError("pricing run contains no results")
    fields = list(rows[0])
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["pricing_run", *fields])
        writer.writeheader()
        for row in rows:
            writer.writerow({"pricing_run": name, **{k: json.dumps(v, sort_keys=True) if isinstance(v, dict) else v for k, v in row.items()}})
    return len(rows)


def sensitivity(session: Session, company: str, baseline: str, recession: str, start: date) -> dict:
    profiles = reference_profiles(session, company, load_demand_config())
    controlled = {}
    for level in (100, 95, 90, 80):
        divisions, regions = defaultdict(float), defaultdict(float)
        for p in profiles:
            value = p.annual_value * (level / 100) ** (p.customer_sensitivity * p.product_sensitivity)
            divisions[p.division] += value
            regions[p.region] += value
        controlled[str(level)] = {"total_gbp": sum(divisions.values()), "division_gbp": dict(divisions), "region_gbp": dict(regions)}
    sensitivities = [p.customer_sensitivity * p.product_sensitivity for p in profiles]
    paths = {}
    for n in (3, 12, 24):
        dates = [date(start.year + (start.month - 1 + i) // 12, (start.month - 1 + i) % 12 + 1, 1) for i in range(n)]
        left, _ = economic_path(session, baseline, dates)
        right, _ = economic_path(session, recession, dates)
        paths[str(n)] = {region: {"baseline_mean": sum(left[d][code] for d in dates) / n,
                                  "recession_mean": sum(right[d][code] for d in dates) / n,
                                  "mean_difference": sum(right[d][code] - left[d][code] for d in dates) / n,
                                  "monthly": [{"date": d.isoformat(), "baseline": left[d][code],
                                               "recession": right[d][code]} for d in dates]}
                         for region, code in REGION_VARIABLE.items()}
    return {"controlled": controlled, "combined_sensitivity": {"min": min(sensitivities), "max": max(sensitivities),
            "mean": sum(sensitivities) / len(sensitivities), "counts": {str(v): sensitivities.count(v) for v in sorted(set(sensitivities))}},
            "economic_paths": paths, "path_note": "fixed synthetic paths; differences are index points"}
