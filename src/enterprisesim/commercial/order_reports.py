"""As-of sales-order, backlog, capacity and export reports."""

import csv
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.order_models import (
    SalesOrder,
    SalesOrderCancellation,
    SalesOrderEvent,
    SalesOrderLine,
)
from enterprisesim.commercial.orders import checked_order_run, order_rows
from enterprisesim.commercial.quotation import checked_quotation_run, decision_rng
from enterprisesim.commercial.quotation_config import QuotationConfig
from enterprisesim.commercial.quotation_models import Quotation, QuotationRun
from enterprisesim.manufacturing.models import ProductProfile
from enterprisesim.manufacturing.standard_cost import StandardCostCalculator
from enterprisesim.models import Company

D = Decimal


def _month(value: date) -> str:
    return value.replace(day=1).isoformat()


def backlog_summary(session: Session, name: str, when: date) -> dict:
    run, rows = order_rows(session, name, when)
    gross = defaultdict(D)
    cancelled = defaultdict(D)
    outstanding = defaultdict(D)
    groups: dict[str, dict[str, dict]] = {
        key: defaultdict(lambda: {"orders": set(), "quantity": 0, "transaction_value": D(0), "frozen_gbp_value": D(0)})
        for key in ("customer", "region", "division", "facility", "sku", "requested_delivery_month")
    }
    credit = defaultdict(lambda: {"quantity": 0, "frozen_gbp_value": D(0), "orders": set()})
    ageing = defaultdict(lambda: {"quantity": 0, "frozen_gbp_value": D(0), "orders": set()})
    overdue_requested: set[str] = set()
    overdue_indicative: set[str] = set()
    for row in rows:
        currency = row["currency"]
        gross[currency] += row["transaction_total"]
        cancelled[currency] += row["cancelled_transaction_value"]
        outstanding[currency] += row["outstanding_transaction_value"]
        outstanding_gbp = row["outstanding_frozen_gbp_value"]
        cancelled_gbp = row["cancelled_frozen_gbp_value"]
        for dimension, key in (
            ("customer", row["customer"]), ("region", row["region"]),
            ("division", row["division"]), ("facility", str(row["facility_id"] or "not_applicable")),
            ("sku", row["sku"]),
            ("requested_delivery_month", _month(row["requested_delivery_date"])),
        ):
            group = groups[dimension][key]
            group["orders"].add(row["order"])
            group["quantity"] += row["outstanding_quantity"]
            group["transaction_value"] += row["outstanding_transaction_value"]
            group["frozen_gbp_value"] += outstanding_gbp
        if row["credit_status"] == "pending_approval" and row["outstanding_quantity"]:
            credit["pending_approval"]["quantity"] += row["outstanding_quantity"]
            credit["pending_approval"]["frozen_gbp_value"] += outstanding_gbp
            credit["pending_approval"]["orders"].add(row["order"])
        elif row["credit_status"] == "released" and row["outstanding_quantity"]:
            credit["released"]["quantity"] += row["outstanding_quantity"]
            credit["released"]["frozen_gbp_value"] += outstanding_gbp
            credit["released"]["orders"].add(row["order"])
        elif row["credit_status"] == "on_hold" and row["outstanding_quantity"]:
            credit["on_hold"]["quantity"] += row["outstanding_quantity"]
            credit["on_hold"]["frozen_gbp_value"] += outstanding_gbp
            credit["on_hold"]["orders"].add(row["order"])
        if row["outstanding_quantity"]:
            band = "0-30" if row["age_days"] <= 30 else "31-60" if row["age_days"] <= 60 else "61-90" if row["age_days"] <= 90 else "90+"
            ageing[band]["quantity"] += row["outstanding_quantity"]
            ageing[band]["frozen_gbp_value"] += outstanding_gbp
            ageing[band]["orders"].add(row["order"])
            if row["past_requested_date"]:
                overdue_requested.add(row["order"])
            if row["past_indicative_date"]:
                overdue_indicative.add(row["order"])

    def clean_groups(source: dict) -> dict:
        return {key: {"order_count": len(value["orders"]), "outstanding_quantity": value["quantity"],
                      "outstanding_transaction_value": str(value["transaction_value"]),
                      "outstanding_frozen_gbp_value": str(value["frozen_gbp_value"])}
                for key, value in sorted(source.items())}

    cancelled_gbp = sum((row["cancelled_frozen_gbp_value"] for row in rows), D(0))
    gross_gbp = sum((row["frozen_gbp_total"] for row in rows), D(0))
    outstanding_gbp = sum((row["outstanding_frozen_gbp_value"] for row in rows), D(0))
    created_by_month: dict[str, dict] = defaultdict(
        lambda: {"order_count": 0, "gross_transaction_value": D(0), "gross_frozen_gbp_value": D(0)})
    for row in rows:
        month = _month(row["created_date"])
        created_by_month[month]["order_count"] += 1
        created_by_month[month]["gross_transaction_value"] += row["transaction_total"]
        created_by_month[month]["gross_frozen_gbp_value"] += row["frozen_gbp_total"]
    for value in created_by_month.values():
        value["gross_transaction_value"] = str(value["gross_transaction_value"])
        value["gross_frozen_gbp_value"] = str(value["gross_frozen_gbp_value"])
    cancellation_tx = dict(sorted((currency, str(value)) for currency, value in cancelled.items()))
    gross_tx = dict(sorted((currency, str(value)) for currency, value in gross.items()))
    outstanding_tx = dict(sorted((currency, str(value)) for currency, value in outstanding.items()))
    return {
        "run": name, "as_of": when.isoformat(), "created_through": run.created_through.isoformat(),
        "horizon": run.horizon.isoformat(), "order_lines": len(rows),
        "gross_order_intake_frozen_gbp": str(gross_gbp),
        "cancelled_order_value_frozen_gbp": str(cancelled_gbp),
        "net_order_intake_frozen_gbp": str(gross_gbp - cancelled_gbp),
        "outstanding_order_value_frozen_gbp": str(outstanding_gbp),
        "gross_order_intake_by_transaction_currency": gross_tx,
        "cancelled_order_value_by_transaction_currency": cancellation_tx,
        "outstanding_order_value_by_transaction_currency": outstanding_tx,
        "order_intake_by_month": dict(sorted(created_by_month.items())),
        "credit_backlog": {key: {"order_count": len(value["orders"]),
                                 "outstanding_quantity": value["quantity"],
                                 "frozen_gbp_value": str(value["frozen_gbp_value"])}
                           for key, value in sorted(credit.items())},
        "outstanding_by": {key: clean_groups(value) for key, value in groups.items()},
        "ageing_days": {key: {"order_count": len(value["orders"]), "outstanding_quantity": value["quantity"],
                              "frozen_gbp_value": str(value["frozen_gbp_value"])}
                        for key, value in sorted(ageing.items())},
        "orders_past_requested_delivery_date": len(overdue_requested),
        "orders_past_indicative_planned_date": len(overdue_indicative),
        "date_note": "Indicative planned dates are not capacity-confirmed commitments.",
    }


def capacity_exposure(session: Session, name: str, when: date) -> dict:
    run, rows = order_rows(session, name, when)
    demand = session.get(CompanySimulationRun, run.company_run_id)
    company = session.get(Company, demand.company_id)
    calculator = StandardCostCalculator(session, company.name)
    if calculator.revision.digest != run.manufacturing_hash:
        raise ValueError("active manufacturing configuration differs from order run")
    centres: dict[str, D] = defaultdict(D)
    labour: dict[str, D] = defaultdict(D)
    outsourcing_units: dict[str, D] = defaultdict(D)
    outsourced_cost: dict[str, D] = defaultdict(D)
    monthly: dict[str, dict[str, D]] = defaultdict(lambda: {
        "machine_hours": D(0), "direct_labour_hours": D(0),
        "outsourced_processing_units": D(0), "outsourced_processing_cost_gbp": D(0),
    })
    categories = defaultdict(lambda: {"lines": 0, "outstanding_quantity": 0, "frozen_gbp_value": D(0)})
    sku_cost: dict[str, dict] = {}
    for row in rows:
        quantity = row["outstanding_quantity"]
        category = categories[row["product_type"]]
        category["lines"] += 1
        category["outstanding_quantity"] += quantity
        category["frozen_gbp_value"] += row["outstanding_frozen_gbp_value"]
        if quantity == 0 or row["product_type"] != "manufactured":
            continue
        if row["sku"] not in sku_cost:
            sku_cost[row["sku"]] = calculator.calculate(row["sku"])
        cost = sku_cost[row["sku"]]
        site = cost["site"]
        month = _month(row["requested_delivery_date"])
        for operation in cost["operations"]:
            if operation["source"] == "internal":
                machine_hours = operation["machine_hours_per_good_unit"] * quantity
                labour_hours = operation["labour_hours_per_good_unit"] * quantity
                centres[operation["centre"]] += machine_hours
                labour[site] += labour_hours
                monthly[month]["machine_hours"] += machine_hours
                monthly[month]["direct_labour_hours"] += labour_hours
            else:
                units = operation["outsourced_units_per_good_unit"] * quantity
                cost_gbp = units * D(str(calculator.design.outsourced_cost_per_unit))
                outsourcing_units[row["sku"]] += units
                outsourced_cost[row["sku"]] += cost_gbp
                monthly[month]["outsourced_processing_units"] += units
                monthly[month]["outsourced_processing_cost_gbp"] += cost_gbp
    return {
        "run": name, "as_of": when.isoformat(), "basis": "gross indicative outstanding manufacturing requirements",
        "exclusions": "Before inventory availability, credit clearance, capacity allocation or production scheduling.",
        "product_types": {key: {"lines": val["lines"], "outstanding_quantity": val["outstanding_quantity"],
                                "frozen_gbp_value": str(val["frozen_gbp_value"])}
                          for key, val in sorted(categories.items())},
        "machine_hours_by_work_centre": {key: str(value) for key, value in sorted(centres.items())},
        "direct_labour_hours_by_facility": {key: str(value) for key, value in sorted(labour.items())},
        "outsourced_processing": {
            sku: {"indicative_units": str(outsourcing_units[sku]), "indicative_cost_gbp": str(outsourced_cost[sku])}
            for sku in sorted(outsourcing_units)},
        "by_requested_delivery_month": {
            month: {key: str(value) for key, value in metrics.items()}
            for month, metrics in sorted(monthly.items())},
    }


def _csv_export(rows: list[dict], path: str | Path, fields: list[str]) -> int:
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: value.isoformat() if isinstance(value, date) else value for key, value in row.items()})
    return len(rows)


def export_orders(session: Session, name: str, when: date, path: str | Path) -> int:
    run, rows = order_rows(session, name, when)
    header_rows = []
    seen = set()
    for row in rows:
        if row["order"] in seen:
            continue
        seen.add(row["order"])
        header_rows.append({
            "order_run": name, "order_id": row["order_id"], "order_reference": row["order"],
            "quotation_id": row["quotation_id"], "quotation_run_id": run.quotation_run_id,
            "company_run_id": run.company_run_id, "customer_id": row["customer_id"],
            "customer": row["customer"], "created_date": row["created_date"], "currency": row["currency"],
            "original_fx_rate": row["original_fx_rate"], "fx_observation_date": row["fx_observation_date"],
            "transaction_total": row["transaction_total"], "frozen_gbp_total": row["frozen_gbp_total"],
            "payment_days": row["payment_days"], "commercial_priority": row["priority"],
            "credit_status": row["credit_status"], "fulfilment_status": row["fulfilment_status"],
            "commercial_status": row["commercial_status"],
        })
    fields = ["order_run", "order_id", "order_reference", "quotation_id", "quotation_run_id", "company_run_id",
              "customer_id", "customer", "created_date", "currency", "original_fx_rate", "fx_observation_date",
              "transaction_total", "frozen_gbp_total", "payment_days", "commercial_priority", "credit_status",
              "fulfilment_status", "commercial_status"]
    return _csv_export(header_rows, path, fields)


def export_order_lines(session: Session, name: str, when: date, path: str | Path) -> int:
    _, rows = order_rows(session, name, when)
    for row in rows:
        row["order_run"] = name
    fields = ["order_run", "order_id", "order", "quotation_id", "proposal_id", "request_id", "customer_id", "customer",
              "product_id", "sku", "division_id", "division", "region", "facility_id", "product_type", "unit",
              "ordered_quantity", "cancelled_quantity", "fulfilled_quantity", "outstanding_quantity", "currency",
              "original_fx_rate", "fx_observation_date",
              "transaction_unit_price", "transaction_total", "frozen_gbp_unit_price", "frozen_gbp_total",
              "cancelled_transaction_value", "cancelled_frozen_gbp_value", "outstanding_transaction_value",
              "outstanding_frozen_gbp_value", "estimated_standard_cost_gbp", "created_date",
              "requested_delivery_date", "indicative_planned_delivery_date", "credit_status",
              "fulfilment_status", "commercial_status"]
    return _csv_export(rows, path, fields)


def export_order_events(session: Session, name: str, when: date, path: str | Path) -> int:
    run = checked_order_run(session, name)
    if when > run.horizon:
        raise ValueError("as-of date exceeds sales order run horizon")
    orders = session.scalars(select(SalesOrder).where(
        SalesOrder.run_id == run.id, SalesOrder.created_date <= when)).all()
    order_map = {order.id: order.reference for order in orders}
    credit_events = session.scalars(select(SalesOrderEvent).where(
        SalesOrderEvent.order_id.in_(order_map), SalesOrderEvent.event_date <= when)).all() if order_map else []
    cancel_events = session.execute(select(SalesOrderCancellation, SalesOrderLine).join(
        SalesOrderLine, SalesOrderLine.id == SalesOrderCancellation.order_line_id).where(
        SalesOrderLine.order_id.in_(order_map), SalesOrderCancellation.event_date <= when)).all() if order_map else []
    events = [{"order_run": name, "order": order_map[event.order_id], "order_line_id": None, "sku": None,
               "event_date": event.event_date, "event_type": event.event_type,
               "value": event.value, "quantity": None, "reason": event.reason}
              for event in credit_events]
    events.extend({"order_run": name, "order": order_map[line.order_id], "order_line_id": line.id, "sku": line.sku,
                   "event_date": event.event_date, "event_type": "cancellation", "value": None,
                   "quantity": event.quantity, "reason": event.reason}
                  for event, line in cancel_events)
    events.sort(key=lambda event: (event["event_date"], event["order"], event["event_type"]))
    return _csv_export(events, path, ["order_run", "order", "order_line_id", "sku", "event_date",
                                      "event_type", "value", "quantity", "reason"])


def _stats(values: list[float]) -> dict:
    values = [float(value) for value in values]
    return {"mean": float(np.mean(values)), "p05": float(np.percentile(values, 5)),
            "p50": float(np.percentile(values, 50)), "p95": float(np.percentile(values, 95))}


def compare_order_strategies(session: Session, reference_name: str, higher_name: str,
                             start_seed: int, count: int) -> dict:
    if count < 30 or count > 10000 or start_seed < 0:
        raise ValueError("strategy comparison requires at least 30 nonnegative paired seeds")
    names = (reference_name, higher_name)
    runs = []
    quotes_by_run = []
    for name in names:
        quote_run = session.scalar(select(QuotationRun).where(QuotationRun.name == name))
        if quote_run is None:
            raise ValueError(f"quotation strategy run not found: {name}")
        quote_run = checked_quotation_run(session, name)
        quotes = session.scalars(select(Quotation).where(
            Quotation.run_id == quote_run.id).order_by(Quotation.reference)).all()
        runs.append(quote_run)
        quotes_by_run.append(quotes)
    if (runs[0].company_run_id != runs[1].company_run_id or runs[0].horizon != runs[1].horizon
            or runs[0].config_hash != runs[1].config_hash):
        raise ValueError("comparison requires the same request dataset, horizon and quotation assumptions")
    populations = [{quote.request_id for quote in quotes} for quotes in quotes_by_run]
    if populations[0] != populations[1]:
        raise ValueError("pricing strategies do not cover the same priced request population")
    config = QuotationConfig.model_validate_json(runs[0].config_json)
    demand = session.get(CompanySimulationRun, runs[0].company_run_id)
    company = session.get(Company, demand.company_id)
    calculator = StandardCostCalculator(session, company.name)
    profiles = {profile.sku: profile for profile in session.scalars(select(ProductProfile))}
    cost_cache: dict[str, dict] = {}
    outcomes = {}
    for quote_run, quotes in zip(runs, quotes_by_run):
        per_seed = []
        for seed in range(start_seed, start_seed + count):
            accepted = []
            for quote in quotes:
                row = json.loads(quote.snapshot_json)
                draw = float(decision_rng(seed, row["request_reference"], "decision").random())
                delay = int(decision_rng(seed, row["request_reference"], "timing")
                            .choice(config.response_days_by_size[row["size"]]))
                response = quote.issue_date + timedelta(days=delay)
                if response <= quote.expiry_date and response <= quote_run.horizon and draw < quote.probability:
                    accepted.append((quote, row))
            count_orders = len(accepted)
            value = sum((D(row["indicative_gbp_total"]) for _, row in accepted), D(0))
            quantities: dict[str, int] = defaultdict(int)
            costed_value = D(0)
            surplus = D(0)
            costed_count = 0
            resource_centres: dict[str, D] = defaultdict(D)
            labour_sites: dict[str, D] = defaultdict(D)
            outsourced_units: dict[str, D] = defaultdict(D)
            outsourced_costs: dict[str, D] = defaultdict(D)
            for _, row in accepted:
                quantities[row["sku"]] += row["quantity"]
                if row["estimated_standard_cost_gbp"] is not None:
                    costed_count += 1
                    costed_value += D(row["indicative_gbp_total"])
                    surplus += (D(row["indicative_gbp_total"])
                                - D(row["estimated_standard_cost_gbp"]) * row["quantity"])
                product = profiles[row["sku"]]
                if product.product_type != "manufactured":
                    continue
                if row["sku"] not in cost_cache:
                    cost_cache[row["sku"]] = calculator.calculate(row["sku"])
                cost = cost_cache[row["sku"]]
                for operation in cost["operations"]:
                    if operation["source"] == "internal":
                        resource_centres[operation["centre"]] += operation["machine_hours_per_good_unit"] * row["quantity"]
                        labour_sites[cost["site"]] += operation["labour_hours_per_good_unit"] * row["quantity"]
                    else:
                        units = operation["outsourced_units_per_good_unit"] * row["quantity"]
                        outsourced_units[row["sku"]] += units
                        outsourced_costs[row["sku"]] += units * D(str(calculator.design.outsourced_cost_per_unit))
            per_seed.append({
                "order_count": count_orders, "frozen_gbp_order_value": float(value),
                "accepted_quantity": sum(quantities.values()), "costed_order_count": costed_count,
                "costed_accepted_value_gbp": float(costed_value),
                "estimated_standard_cost_surplus_gbp": float(surplus),
                "sku_quantities": dict(quantities),
                "machine_hours_by_work_centre": dict(resource_centres),
                "direct_labour_hours_by_facility": dict(labour_sites),
                "outsourced_processing_units_by_sku": dict(outsourced_units),
                "outsourced_processing_cost_gbp_by_sku": dict(outsourced_costs),
            })
        outcomes[quote_run.name] = per_seed
    result = {}
    for name, samples in outcomes.items():
        keys = ("order_count", "frozen_gbp_order_value", "accepted_quantity", "costed_order_count",
                "costed_accepted_value_gbp",
                "estimated_standard_cost_surplus_gbp")
        result[name] = {key: _stats([sample[key] for sample in samples]) for key in keys}
        result[name]["cost_coverage_rate"] = _stats(
            [sample["costed_order_count"] / sample["order_count"] if sample["order_count"] else 0
             for sample in samples])
        result[name]["costed_value_coverage_rate"] = _stats(
            [sample["costed_accepted_value_gbp"] / sample["frozen_gbp_order_value"]
             if sample["frozen_gbp_order_value"] else 0 for sample in samples])
        result[name]["mean_sku_quantities"] = {
            sku: float(np.mean([sample["sku_quantities"].get(sku, 0) for sample in samples]))
            for sku in sorted({sku for sample in samples for sku in sample["sku_quantities"]})}
        for output_key, sample_key in (("machine_hours_by_work_centre", "machine_hours_by_work_centre"),
                                       ("direct_labour_hours_by_facility", "direct_labour_hours_by_facility"),
                                       ("outsourced_processing_units_by_sku", "outsourced_processing_units_by_sku"),
                                       ("outsourced_processing_cost_gbp_by_sku",
                                        "outsourced_processing_cost_gbp_by_sku")):
            identifiers = sorted({key for sample in samples for key in sample[sample_key]})
            result[name][output_key] = {identifier: _stats(
                [sample[sample_key].get(identifier, 0) for sample in samples]) for identifier in identifiers}
        result[name]["cost_coverage"] = {
            "supported_accepted_order_count": _stats([sample["costed_order_count"] for sample in samples]),
            "total_accepted_order_count": _stats([sample["order_count"] for sample in samples]),
        }
    return {"paired_seeds": count, "start_seed": start_seed, "quotation_runs": list(names),
            "note": "Accepted quotation values are not realised sales, revenue or accounting profit.",
            "strategies": result}
