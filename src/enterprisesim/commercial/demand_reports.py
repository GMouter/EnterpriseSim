"""Read-only run validation, aggregation, export and paired diagnostics."""

import csv
import json
from datetime import date
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand import (REGION_VARIABLE, customer_fingerprint, economic_path,
                                              expected_quantity, reference_profiles, requests_for, selected_months)
from enterprisesim.commercial.demand_config import DemandConfig
from enterprisesim.commercial.demand_models import CompanySimulationRun, ExpectedDemand, PurchaseRequest
from enterprisesim.commercial.event_models import ContractDemand
from enterprisesim.economics.models import EconomicRun
from enterprisesim.manufacturing.activation_models import ManufacturingRevision
from enterprisesim.manufacturing.active import digest, master_fingerprint, resolve
from enterprisesim.manufacturing.models import CustomerProfile, FactoryProfile, ProductProfile
from enterprisesim.models import Product, ProductDivision


def checked_run(session: Session, name: str) -> CompanySimulationRun:
    run = session.scalar(select(CompanySimulationRun).where(CompanySimulationRun.name == name))
    if run is None:
        raise ValueError(f"company run not found: {name}")
    revision = session.get(ManufacturingRevision, run.manufacturing_revision_id)
    if (revision is None or revision.company_id != run.company_id or revision.version != run.manufacturing_version
            or revision.digest != run.manufacturing_hash or digest(revision.payload) != revision.digest
            or revision.master_digest != master_fingerprint(session, run.company_id)):
        raise ValueError("manufacturing configuration or master fingerprint changed")
    if customer_fingerprint(session, run.company_id) != run.master_hash:
        raise ValueError("customer master fingerprint changed")
    if digest(run.configuration_json) != run.configuration_hash:
        raise ValueError("demand configuration fingerprint changed")
    DemandConfig.model_validate_json(run.configuration_json)
    economic = session.get(EconomicRun, run.economic_run_id)
    if economic is None:
        raise ValueError("economic run missing")
    _, economic_hash = economic_path(session, economic.name, selected_months(run.start_date, run.end_date))
    if economic_hash != run.economic_hash:
        raise ValueError("economic run fingerprint changed")
    return run


def summary(session: Session, name: str, dimension: str) -> list[dict]:
    if dimension not in {"product", "division", "customer", "region", "facility"}:
        raise ValueError("unknown summary dimension")
    run = checked_run(session, name)
    rows = session.execute(select(ExpectedDemand, CustomerProfile, ProductProfile, ProductDivision)
                           .join(CustomerProfile, CustomerProfile.customer_id == ExpectedDemand.customer_id)
                           .join(ProductProfile, ProductProfile.product_id == ExpectedDemand.product_id)
                           .join(Product, Product.id == ProductProfile.product_id)
                           .join(ProductDivision, ProductDivision.id == Product.division_id)
                           .where(ExpectedDemand.run_id == run.id)).all()
    factories = {f.facility_id: f.code for f in session.scalars(select(FactoryProfile))}
    groups = {}
    pair_group = {}
    for item, customer, product, division in rows:
        key_value = {"product": product.sku, "division": division.name, "customer": customer.code,
                     "region": customer.region, "facility": factories.get(product.facility_id, "not_applicable")}[dimension]
        key = (item.month, key_value)
        group = groups.setdefault(key, {"month": item.month.isoformat(), dimension: key_value,
                                        "expected_quantity": 0.0, "expected_reference_value_gbp": 0.0,
                                        "requested_quantity": 0, "requested_reference_value_gbp": 0.0,
                                        "request_count": 0, "max_request_quantity": 0})
        group["expected_quantity"] += item.expected_quantity
        group["expected_reference_value_gbp"] += item.expected_quantity * float(item.reference_price)
        pair_group[(item.month, item.customer_id, item.product_id)] = key
    contract_rows = session.execute(
        select(ContractDemand, CustomerProfile, ProductProfile, ProductDivision)
        .join(CustomerProfile, CustomerProfile.customer_id == ContractDemand.customer_id)
        .join(ProductProfile, ProductProfile.product_id == ContractDemand.product_id)
        .join(Product, Product.id == ProductProfile.product_id)
        .join(ProductDivision, ProductDivision.id == Product.division_id)
        .where(ContractDemand.company_run_id == run.id)
    ).all()
    for item, customer, product, division in contract_rows:
        key_value = {"product": product.sku, "division": division.name, "customer": customer.code,
                     "region": customer.region, "facility": factories.get(product.facility_id, "not_applicable")}[dimension]
        key = (item.month, key_value)
        group = groups.setdefault(key, {"month": item.month.isoformat(), dimension: key_value,
                                        "expected_quantity": 0.0, "expected_reference_value_gbp": 0.0,
                                        "requested_quantity": 0, "requested_reference_value_gbp": 0.0,
                                        "request_count": 0, "max_request_quantity": 0})
        group["expected_quantity"] += item.expected_quantity
        group["expected_reference_value_gbp"] += item.expected_quantity * float(product.selling_price)
        pair_group[(item.month, item.customer_id, item.product_id)] = key
    for item in session.scalars(select(PurchaseRequest).where(PurchaseRequest.run_id == run.id)):
        month = item.request_date.replace(day=1)
        key = pair_group.get((month, item.customer_id, item.product_id))
        if key is None:
            raise ValueError("purchase request has no corresponding expected demand")
        group = groups[key]
        group["requested_quantity"] += item.quantity
        group["requested_reference_value_gbp"] += float(item.reference_value)
        group["request_count"] += 1
        group["max_request_quantity"] = max(group["max_request_quantity"], item.quantity)
    for group in groups.values():
        group["requested_reference_value_gbp"] = round(group["requested_reference_value_gbp"], 2)
        group["mean_request_quantity"] = (group["requested_quantity"] / group["request_count"]
                                          if group["request_count"] else None)
    return [groups[key] for key in sorted(groups)]


def export_requests(session: Session, name: str, output: str | Path) -> int:
    run = checked_run(session, name)
    rows = session.execute(select(PurchaseRequest, CustomerProfile, ProductProfile)
                           .join(CustomerProfile, CustomerProfile.customer_id == PurchaseRequest.customer_id)
                           .join(ProductProfile, ProductProfile.product_id == PurchaseRequest.product_id)
                           .where(PurchaseRequest.run_id == run.id).order_by(PurchaseRequest.reference)).all()
    with Path(output).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["run", "request_id", "customer_code", "sku", "unit", "request_date", "delivery_date",
                         "quantity", "reference_unit_price_gbp", "reference_value_gbp"])
        for req, customer, product in rows:
            writer.writerow([run.name, req.reference, customer.code, product.sku, product.unit, req.request_date,
                             req.delivery_date, req.quantity, req.reference_price, req.reference_value])
    return len(rows)


def paired_ensemble(session: Session, company_name: str, baseline: str, other: str, start: date, end: date,
                    start_seed: int, count: int, config: DemandConfig) -> dict:
    if count < 2 or count > 10000 or start_seed < 0 or start_seed + count > 2147483648:
        raise ValueError("invalid paired ensemble seed range or count")
    economic_runs = [session.scalar(select(EconomicRun).where(EconomicRun.name == name)) for name in (baseline, other)]
    if any(run is None or run.mode != "synthetic" or run.seed is None for run in economic_runs):
        raise ValueError("paired comparison requires two synthetic economic runs")
    left_run, right_run = economic_runs
    left_config = json.loads(left_run.config_json)
    right_config = json.loads(right_run.config_json)
    left_config.pop("scenarios", None)
    right_config.pop("scenarios", None)
    if left_run.seed != right_run.seed or left_config != right_config:
        raise ValueError("paired economic runs require equal seeds and model parameters")
    dates = selected_months(start, end)
    left, _ = economic_path(session, baseline, dates)
    right, _ = economic_path(session, other, dates)
    profiles = reference_profiles(session, company_name, config)
    resolve(session, company_name)
    scenarios = []
    for seed in range(start_seed, start_seed + count):
        totals = [0.0, 0.0]
        expected_totals = [0.0, 0.0]
        for when in dates:
            for profile in profiles:
                for i, path in enumerate((left, right)):
                    expected = expected_quantity(profile, when, path[when][REGION_VARIABLE[profile.region]], config)
                    expected_totals[i] += expected * float(profile.price)
                    totals[i] += sum(q for _, q in requests_for(profile, when, expected, seed, config)) * float(profile.price)
        scenarios.append({"seed": seed, "baseline_gbp": totals[0], "other_gbp": totals[1],
                          "difference_gbp": totals[1] - totals[0], "baseline_expected_gbp": expected_totals[0],
                          "other_expected_gbp": expected_totals[1]})
    def stats(key):
        values = np.array([item[key] for item in scenarios])
        return {"mean": float(values.mean()), "std": float(values.std(ddof=1)),
                "min": float(values.min()), "median": float(np.median(values)), "max": float(values.max())}
    return {"baseline": baseline, "other": other, "count": count, "start": start.isoformat(), "end": end.isoformat(),
            "note": "Paired demand seeds; both economic paths are fixed across seeds.",
            "baseline_requested_gbp": stats("baseline_gbp"), "other_requested_gbp": stats("other_gbp"),
            "difference_gbp": stats("difference_gbp"), "runs": scenarios}
