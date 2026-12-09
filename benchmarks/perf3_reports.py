"""Fingerprint derived reports from an isolated benchmark SQLite database."""

import argparse
import hashlib
import json
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit import credit_summary, reservation_rows
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.event_reports import compare_event_scenarios
from enterprisesim.commercial.events import customer_state_at
from enterprisesim.commercial.orders import order_rows
from enterprisesim.commercial.pricing_reports import results as pricing_results
from enterprisesim.commercial.quotation_reports import summary as quotation_summary
from enterprisesim.commercial.receivables import reconcile_opening
from enterprisesim.config import load_config
from enterprisesim.db import make_engine
from enterprisesim.execution.service import production_execution_report
from enterprisesim.inventory.reports import reconcile_opening_inventory
from enterprisesim.models import Company, Customer, JournalEntry
from enterprisesim.mrp.reports import mrp_report
from enterprisesim.reports import opening_balance_sheet
from enterprisesim.scheduling.service import schedule_report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("scenario", choices=("events", "mrp"))
    parser.add_argument("output")
    args = parser.parse_args()
    engine = make_engine("sqlite:///" + args.database.replace("\\", "/"))
    as_of = date(2026, 3, 31)
    values = {}
    with Session(engine) as session:
        company = session.scalar(select(Company).where(Company.name == load_config().name))
        accounts = opening_balance_sheet(session, company.id)
        values["opening"] = {
            classification: str(sum(
                (r.debit - r.credit if classification == "asset" else r.credit - r.debit
                 for r in accounts if r.classification == classification), Decimal(0)))
            for classification in ("asset", "liability", "equity")
        }
        values["journal_count"] = session.scalar(select(func.count()).select_from(JournalEntry))
        values["receivables"] = reconcile_opening(session, company.name)
        if args.scenario == "events":
            demand_names = ("events-baseline", "events-injected")
            for suffix in ("baseline", "injected"):
                values[f"pricing_{suffix}"] = pricing_results(session, f"events-pricing-{suffix}")[1]
                values[f"quotation_{suffix}"] = quotation_summary(session, f"events-quotations-{suffix}", as_of)
                for when in (date(2026, 2, 1), as_of):
                    values[f"orders_{suffix}_{when}"] = order_rows(session, f"events-orders-{suffix}", when)[1]
                values[f"credit_{suffix}"] = credit_summary(session, f"events-credit-{suffix}", as_of)
                values[f"reservations_{suffix}"] = reservation_rows(session, f"events-credit-{suffix}", as_of)
            values["event_comparison"] = compare_event_scenarios(
                session, *demand_names, "events-quotations-baseline", "events-quotations-injected",
                "events-orders-baseline", "events-orders-injected", "events-credit-baseline",
                "events-credit-injected", as_of,
            )
        else:
            demand_names = ("mrp-demand",)
            values["inventory"] = reconcile_opening_inventory(session, company.name)
            values["mrp"] = mrp_report(session, "execution-source")
            values["schedule"] = schedule_report(session, "execution-schedule")
            values["execution"] = production_execution_report(session, "execution-test", as_of)
        customer_ids = session.scalars(select(Customer.id).where(Customer.company_id == company.id)).all()
        for name in demand_names:
            run = session.scalar(select(CompanySimulationRun).where(CompanySimulationRun.name == name))
            for when in (date(2026, 1, 15), date(2026, 2, 1), as_of):
                values[f"states_{name}_{when}"] = {
                    customer_id: customer_state_at(session, run.id, customer_id, when)
                    for customer_id in customer_ids
                }
    engine.dispose()
    fingerprints = {
        name: hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
        for name, value in values.items()
    }
    result = {"sha256": fingerprints, "controls": {
        key: values[key] for key in ("opening", "journal_count", "receivables", "inventory") if key in values
    }}
    with open(args.output, "w", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, sort_keys=True)


if __name__ == "__main__":
    main()
