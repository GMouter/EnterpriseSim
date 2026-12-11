"""Command-line entry points."""

import argparse
import csv
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.db import database_url, initialize_database, make_engine
from enterprisesim.models import Company
from enterprisesim.reports import opening_balance_sheet, trial_balance
from enterprisesim.seed import seed_database
from enterprisesim.economics.config import ModelConfig, load_economic_config
from enterprisesim.economics.ensemble import ensemble_diagnostics
from enterprisesim.economics.historical import import_history
from enterprisesim.economics.store import dataset, diagnostics, get_run, save_simulation
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.feasibility import feasibility_audit
from enterprisesim.manufacturing.design_comparison import compare_designs
from enterprisesim.manufacturing.design_config import load_design_config
from enterprisesim.manufacturing.active import activate, load_policy, resolve
from enterprisesim.manufacturing.standard_cost import StandardCostCalculator
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.commercial.health import load_health_config, preview_health
from enterprisesim.commercial.demand import reference_profiles, reference_summary, simulate_demand
from enterprisesim.commercial.demand_config import load_demand_config
from enterprisesim.commercial.demand_reports import export_requests, paired_ensemble, summary as demand_summary
from enterprisesim.commercial.event_config import InjectedCommercialEvent, load_commercial_event_config
from enterprisesim.commercial.events import customer_state_report, event_rows
from enterprisesim.commercial.event_reports import compare_event_scenarios, export_events
from enterprisesim.inventory.service import OPENING_RUN_KEY, create_inventory_run, seed_opening_inventory
from enterprisesim.inventory.reports import (
    export_inventory,
    inventory_balance_report,
    inventory_location_report,
    inventory_valuation_report,
    inventory_wip_report,
    reconcile_opening_inventory,
)
from enterprisesim.procurement.config import load_procurement_config
from enterprisesim.procurement.service import (
    cancel_purchase_order_line,
    create_demonstration_requisitions,
    create_procurement_run,
    create_requisition,
    generate_purchase_orders,
    process_goods_receipts,
    run_procurement_demonstration,
    seed_supplier_commercial_profiles,
    select_suppliers,
    simulate_deliveries,
)
from enterprisesim.procurement.reports import (
    compare_procurement_strategies,
    export_procurement,
    procurement_snapshot,
    supplier_performance_report,
    supplier_profile_report,
)
from enterprisesim.mrp.config import load_mrp_config
from enterprisesim.mrp.service import plan_mrp, release_mrp_requisitions
from enterprisesim.mrp.reports import compare_mrp_runs, export_mrp, mrp_report
from enterprisesim.scheduling.config import (
    CapacityOverrides,
    load_scheduling_config,
)
from enterprisesim.scheduling.models import SchedulingRun
from enterprisesim.scheduling.service import schedule_production, schedule_report, validate_schedule
from enterprisesim.scheduling.reports import compare_schedules, export_schedule
from enterprisesim.scheduling.demo import (
    run_scheduling_completion_demonstration,
    run_scheduling_demonstration,
)
from enterprisesim.execution.config import load_execution_config
from enterprisesim.execution.evidence import (
    production_operation_execution_report,
    record_operation_execution_event,
    register_outsourced_processing_job,
)
from enterprisesim.execution.materials import (
    issue_production_material,
    manufacturing_material_reconciliation_report,
    record_production_material_event,
    reverse_production_material_event,
    validate_manufacturing_materials,
)
from enterprisesim.execution.service import (
    cancel_released_production_order,
    create_execution_plan_revision,
    create_execution_run,
    export_production_execution,
    generate_production_orders,
    production_execution_report,
    release_production_orders,
    run_production_release_demonstration,
    validate_production_execution,
)
from enterprisesim.commercial.pricing_config import PricingConfig, load_pricing_config
from enterprisesim.commercial.pricing import run_pricing
from enterprisesim.commercial.pricing_reports import report as pricing_report, export as export_pricing, sensitivity
from enterprisesim.commercial.quotation_config import load_quotation_config
from enterprisesim.commercial.quotation import generate as generate_quotations, simulate_conversion, checked_quotation_run, transition
from enterprisesim.commercial.quotation_models import Quotation
from enterprisesim.commercial.quotation_reports import summary as quotation_summary, export as export_quotations, compare_strategies
from enterprisesim.commercial.orders import generate_orders, cancel_order_line
from enterprisesim.commercial.order_reports import (backlog_summary, capacity_exposure, export_orders,
                                                       export_order_lines, export_order_events,
                                                       compare_order_strategies)
from enterprisesim.commercial.credit_config import load_credit_config
from enterprisesim.commercial.credit_models import CreditExposureSnapshot, CreditRun
from enterprisesim.commercial.order_models import OrderRun
from enterprisesim.commercial.credit import (
    add_manual_override,
    assess_credit,
    compare_credit_policies,
    compare_exposure_profiles,
    credit_summary,
    customer_exposure_report,
    export_credit_decisions,
    export_credit_events,
    export_credit_overrides,
    export_credit_reservations,
    export_customer_exposures,
    generate_demonstration_snapshot,
    reservation_rows,
)
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.manufacturing.reports import centre_capacity, export_master_data, production_cost, validate_master_data
from enterprisesim.manufacturing.models import ProductProfile, WorkCentre, WorkforcePlan, CostCentre, FactoryProfile, CustomerProfile, SupplierMaterial, Material


def load_comparison_config(config_json: str) -> dict:
    return ModelConfig.model_validate_json(config_json).model_dump(exclude={"scenarios"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="enterprisesim")
    parser.add_argument("--database-url", default=database_url())
    parser.add_argument("--config", default=os.environ.get("ENTERPRISESIM_CONFIG"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db")
    sub.add_parser("seed")
    tb = sub.add_parser("trial-balance")
    tb.add_argument("--as-of", type=date.fromisoformat)
    sub.add_parser("opening-balance-sheet")
    ec = sub.add_parser("validate-economics")
    ec.add_argument("--economic-config")
    scenarios = sub.add_parser("list-scenarios")
    scenarios.add_argument("--economic-config")
    ensemble = sub.add_parser("economic-ensemble")
    ensemble.add_argument("--economic-config")
    ensemble.add_argument("--start-seed", type=int, default=0)
    ensemble.add_argument("--count", type=int, default=100)
    ensemble.add_argument("--start", type=date.fromisoformat, default=date(2026, 1, 1))
    ensemble.add_argument("--end", type=date.fromisoformat, default=date(2027, 12, 1))
    sim = sub.add_parser("simulate-economics")
    sim.add_argument("--economic-config")
    sim.add_argument("--scenario", required=True)
    sim.add_argument("--run", required=True)
    sim.add_argument("--seed", type=int)
    imp = sub.add_parser("import-economics")
    imp.add_argument("csv")
    imp.add_argument("--run", required=True)
    imp.add_argument("--missing", choices=["error", "omit"], default="error")
    imp.add_argument("--selection", choices=["latest_available", "exact_month"], default="latest_available")
    exp = sub.add_parser("export-economics")
    exp.add_argument("--run", required=True)
    exp.add_argument("--output", required=True)
    diag = sub.add_parser("diagnose-economics")
    diag.add_argument("--run", required=True)
    comp = sub.add_parser("compare-economics")
    comp.add_argument("--baseline", required=True)
    comp.add_argument("--run", required=True)
    mseed = sub.add_parser("seed-manufacturing")
    mseed.add_argument("--manufacturing-config")
    sub.add_parser("validate-master-data")
    sub.add_parser("product-catalogue")
    bom = sub.add_parser("bom-cost")
    bom.add_argument("--sku", required=True)
    sub.add_parser("work-centre-capacity")
    audit = sub.add_parser("manufacturing-feasibility")
    audit.add_argument("--practical-utilisation", type=Decimal, default=Decimal("0.85"))
    audit.add_argument("--working-weeks", type=Decimal, default=Decimal("46"))
    designs = sub.add_parser("compare-manufacturing-designs")
    designs.add_argument("--design-config")
    activation = sub.add_parser("activate-manufacturing")
    activation.add_argument("--design", choices=["original", "hybrid"], default="hybrid")
    activation.add_argument("--design-config")
    activation.add_argument("--cost-policy")
    activation.add_argument("--replace", action="store_true")
    sub.add_parser("active-manufacturing")
    sub.add_parser("active-manufacturing-report")
    standard = sub.add_parser("standard-cost")
    standard.add_argument("--sku", required=True)
    ref = sub.add_parser("reference-demand")
    ref.add_argument("--output")
    ref.add_argument("--demand-config")
    ref_validate = sub.add_parser("validate-reference-demand")
    ref_validate.add_argument("--demand-config")
    demand = sub.add_parser("simulate-demand")
    demand.add_argument("--economic-run", required=True)
    demand.add_argument("--run", required=True)
    demand.add_argument("--start", type=date.fromisoformat, required=True)
    demand.add_argument("--end", type=date.fromisoformat, required=True)
    demand.add_argument("--seed", type=int, required=True)
    demand.add_argument("--demand-config")
    event_validate = sub.add_parser("validate-commercial-events")
    event_validate.add_argument("--event-config")
    event_generate = sub.add_parser("generate-commercial-events")
    event_generate.add_argument("--economic-run", required=True)
    event_generate.add_argument("--run", required=True)
    event_generate.add_argument("--start", type=date.fromisoformat, required=True)
    event_generate.add_argument("--end", type=date.fromisoformat, required=True)
    event_generate.add_argument("--seed", type=int, required=True)
    event_generate.add_argument("--event-seed", type=int, required=True)
    event_generate.add_argument("--demand-config")
    event_generate.add_argument("--event-config")
    event_inject = sub.add_parser("inject-commercial-events")
    event_inject.add_argument("--economic-run", required=True)
    event_inject.add_argument("--run", required=True)
    event_inject.add_argument("--start", type=date.fromisoformat, required=True)
    event_inject.add_argument("--end", type=date.fromisoformat, required=True)
    event_inject.add_argument("--seed", type=int, required=True)
    event_inject.add_argument("--events", required=True)
    event_inject.add_argument("--demand-config")
    event_inject.add_argument("--event-config")
    for command_name in ("customer-state-report", "commercial-events"):
        event_report = sub.add_parser(command_name)
        event_report.add_argument("--run", required=True)
        event_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    event_export = sub.add_parser("export-commercial-events")
    event_export.add_argument("--run", required=True)
    event_export.add_argument("--as-of", type=date.fromisoformat, required=True)
    event_export.add_argument("--output", required=True)
    event_compare = sub.add_parser("compare-commercial-events")
    for argument in (
        "baseline-demand", "event-demand", "baseline-quotation", "event-quotation",
        "baseline-order", "event-order", "baseline-credit", "event-credit",
    ):
        event_compare.add_argument("--" + argument, required=True)
    event_compare.add_argument("--as-of", type=date.fromisoformat, required=True)
    demand_report = sub.add_parser("demand-summary")
    demand_report.add_argument("--run", required=True)
    demand_report.add_argument("--by", choices=["product", "division", "customer", "region", "facility"], required=True)
    demand_export = sub.add_parser("export-demand")
    demand_export.add_argument("--run", required=True)
    demand_export.add_argument("--output", required=True)
    demand_compare = sub.add_parser("compare-demand")
    demand_compare.add_argument("--baseline", required=True)
    demand_compare.add_argument("--other", required=True)
    demand_compare.add_argument("--start", type=date.fromisoformat, required=True)
    demand_compare.add_argument("--end", type=date.fromisoformat, required=True)
    demand_compare.add_argument("--start-seed", type=int, default=0)
    demand_compare.add_argument("--count", type=int, default=30)
    demand_compare.add_argument("--demand-config")
    pc = sub.add_parser("validate-pricing")
    pc.add_argument("--pricing-config")
    pr = sub.add_parser("price-demand")
    pr.add_argument("--demand-run", required=True)
    pr.add_argument("--run", required=True)
    pr.add_argument("--pricing-config")
    ps = sub.add_parser("pricing-summary")
    ps.add_argument("--run", required=True)
    ps.add_argument("--by", choices=["all", "product", "division", "region", "currency"], default="all")
    px = sub.add_parser("export-pricing")
    px.add_argument("--run", required=True)
    px.add_argument("--output", required=True)
    pp = sub.add_parser("compare-pricing")
    pp.add_argument("--runs", nargs="+", required=True)
    pd = sub.add_parser("demand-sensitivity")
    pd.add_argument("--baseline", required=True)
    pd.add_argument("--recession", required=True)
    pd.add_argument("--start", type=date.fromisoformat, default=date(2026, 1, 1))
    qc = sub.add_parser("validate-quotations")
    qc.add_argument("--quotation-config")
    qg = sub.add_parser("generate-quotations")
    qg.add_argument("--pricing-run", required=True)
    qg.add_argument("--run", required=True)
    qg.add_argument("--horizon", type=date.fromisoformat, required=True)
    qg.add_argument("--quotation-config")
    qs = sub.add_parser("simulate-quotations")
    qs.add_argument("--run", required=True)
    qs.add_argument("--seed", type=int, required=True)
    qr = sub.add_parser("quotation-summary")
    qr.add_argument("--run", required=True)
    qr.add_argument("--as-of", type=date.fromisoformat, required=True)
    qe = sub.add_parser("export-quotations")
    qe.add_argument("--run", required=True)
    qe.add_argument("--as-of", type=date.fromisoformat, required=True)
    qe.add_argument("--output", required=True)
    qw = sub.add_parser("withdraw-quotation")
    qw.add_argument("--run", required=True)
    qw.add_argument("--quotation", required=True)
    qw.add_argument("--date", type=date.fromisoformat, required=True)
    qw.add_argument("--reason", required=True)
    qcomp = sub.add_parser("compare-quotation-strategies")
    qcomp.add_argument("--runs", nargs="+", required=True)
    qcomp.add_argument("--start-seed", type=int, default=0)
    qcomp.add_argument("--count", type=int, default=30)
    og = sub.add_parser("generate-orders")
    og.add_argument("--quotation-run", required=True)
    og.add_argument("--run", required=True)
    og.add_argument("--created-through", type=date.fromisoformat, required=True)
    for command_name in ("order-summary", "backlog-report", "order-intake-report", "backlog-capacity"):
        order_report = sub.add_parser(command_name)
        order_report.add_argument("--run", required=True)
        order_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    oc = sub.add_parser("cancel-order")
    oc.add_argument("--run", required=True)
    oc.add_argument("--order", required=True)
    oc.add_argument("--sku", required=True)
    oc.add_argument("--date", type=date.fromisoformat, required=True)
    oc.add_argument("--quantity", type=int, required=True)
    oc.add_argument("--reason", required=True)
    for command_name in ("export-sales-orders", "export-order-lines", "export-order-events"):
        order_export = sub.add_parser(command_name)
        order_export.add_argument("--run", required=True)
        order_export.add_argument("--as-of", type=date.fromisoformat, required=True)
        order_export.add_argument("--output", required=True)
    ocmp = sub.add_parser("compare-order-strategies")
    ocmp.add_argument("--reference-run", required=True)
    ocmp.add_argument("--higher-run", required=True)
    ocmp.add_argument("--start-seed", type=int, default=0)
    ocmp.add_argument("--count", type=int, default=30)
    credit_validate = sub.add_parser("validate-credit-config")
    credit_validate.add_argument("--credit-config")
    credit_snapshot = sub.add_parser("generate-credit-snapshot")
    credit_snapshot.add_argument("--company")
    credit_snapshot.add_argument("--name", required=True)
    credit_snapshot.add_argument("--date", type=date.fromisoformat, required=True)
    credit_snapshot.add_argument("--profile", choices=["healthy", "normal", "distressed"], required=True)
    credit_snapshot.add_argument("--reference-amount-gbp", type=Decimal, default=Decimal("12000000.00"))
    credit_snapshot.add_argument("--credit-config")
    credit_assess = sub.add_parser("assess-credit")
    credit_assess.add_argument("--order-run", required=True)
    credit_assess.add_argument("--snapshot", required=True)
    credit_assess.add_argument("--run", required=True)
    credit_assess.add_argument("--policy", choices=["conservative", "balanced", "growth"], required=True)
    credit_assess.add_argument("--as-of", type=date.fromisoformat, required=True)
    credit_assess.add_argument("--credit-config")
    credit_reassess = sub.add_parser("reassess-credit")
    credit_reassess.add_argument("--run", required=True)
    credit_reassess.add_argument("--as-of", type=date.fromisoformat, required=True)
    credit_reassess.add_argument("--credit-config")
    for command_name in ("credit-summary", "customer-credit-exposure", "credit-reservations"):
        credit_report = sub.add_parser(command_name)
        credit_report.add_argument("--run", required=True)
        credit_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    credit_compare = sub.add_parser("compare-credit-policies")
    credit_compare.add_argument("--order-run", required=True)
    credit_compare.add_argument("--snapshot", required=True)
    credit_compare.add_argument("--as-of", type=date.fromisoformat, required=True)
    credit_compare.add_argument("--run-prefix", default="credit-compare")
    credit_compare.add_argument("--policies", nargs="+", choices=["conservative", "balanced", "growth"])
    credit_compare.add_argument("--credit-config")
    profile_compare = sub.add_parser("compare-credit-profiles")
    profile_compare.add_argument("--order-run", required=True)
    profile_compare.add_argument("--snapshots", nargs="+", required=True)
    profile_compare.add_argument("--as-of", type=date.fromisoformat, required=True)
    profile_compare.add_argument("--policy", choices=["conservative", "balanced", "growth"], default="balanced")
    profile_compare.add_argument("--run-prefix", default="credit-profile")
    profile_compare.add_argument("--credit-config")
    credit_override = sub.add_parser("manual-credit-override")
    credit_override.add_argument("--run", required=True)
    credit_override.add_argument("--order", required=True)
    credit_override.add_argument("--status", choices=["approved", "held", "rejected"], required=True)
    credit_override.add_argument("--date", type=date.fromisoformat, required=True)
    credit_override.add_argument("--authorized-by", required=True)
    credit_override.add_argument("--reason", required=True)
    for command_name in ("export-credit-decisions", "export-customer-exposures",
                         "export-credit-reservations", "export-credit-events", "export-credit-overrides"):
        credit_export = sub.add_parser(command_name)
        credit_export.add_argument("--run", required=True)
        credit_export.add_argument("--as-of", type=date.fromisoformat, required=True)
        credit_export.add_argument("--output", required=True)
    sub.add_parser("seed-opening-receivables")
    sub.add_parser("reconcile-opening-receivables")
    health = sub.add_parser("compare-receivables-health")
    health.add_argument("--health-config")
    sub.add_parser("workforce-report")
    sub.add_parser("customer-concentration")
    sub.add_parser("supplier-dependencies")
    master_export = sub.add_parser("export-master-data")
    master_export.add_argument("--output", required=True)
    master_export.add_argument("--kind", choices=["products", "materials", "customers", "suppliers", "supplier-materials",
                                                   "workforce", "bom", "routings", "work-centres"], default="products")
    sub.add_parser("seed-opening-inventory")
    sub.add_parser("reconcile-opening-inventory")
    inventory_balance = sub.add_parser("inventory-balance")
    inventory_balance.add_argument("--run", default=OPENING_RUN_KEY)
    inventory_balance.add_argument("--as-of", type=date.fromisoformat, required=True)
    sub.add_parser("inventory-locations")
    for command_name in ("inventory-valuation", "inventory-wip"):
        inventory_report = sub.add_parser(command_name)
        inventory_report.add_argument("--run", default=OPENING_RUN_KEY)
        inventory_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    inventory_export = sub.add_parser("export-inventory")
    inventory_export.add_argument("--run", default=OPENING_RUN_KEY)
    inventory_export.add_argument("--as-of", type=date.fromisoformat, required=True)
    inventory_export.add_argument("--output", required=True)
    inventory_run = sub.add_parser("create-inventory-run")
    inventory_run.add_argument("--run", required=True)
    inventory_run.add_argument("--start", type=date.fromisoformat, required=True)
    inventory_run.add_argument("--end", type=date.fromisoformat)
    inventory_run.add_argument("--run-type", choices=["operational", "demonstration"], default="demonstration")
    procurement_config = sub.add_parser("validate-procurement-config")
    procurement_config.add_argument("--procurement-config")
    profile_seed = sub.add_parser("seed-supplier-profiles")
    profile_seed.add_argument("--procurement-config")
    profile_report = sub.add_parser("supplier-profile-report")
    profile_report.add_argument("--procurement-config")
    procurement_run = sub.add_parser("create-procurement-run")
    procurement_run.add_argument("--run", required=True)
    procurement_run.add_argument("--inventory-run", required=True)
    procurement_run.add_argument("--economic-run", required=True)
    procurement_run.add_argument("--strategy", choices=["cost-focused", "balanced", "resilience-focused"], required=True)
    procurement_run.add_argument("--start", type=date.fromisoformat, required=True)
    procurement_run.add_argument("--end", type=date.fromisoformat)
    procurement_run.add_argument("--seed", type=int, default=3502026)
    procurement_run.add_argument("--procurement-config")
    requisition = sub.add_parser("create-procurement-requisition")
    requisition.add_argument("--run", required=True)
    requisition.add_argument("--reference", required=True)
    requisition.add_argument("--request-date", type=date.fromisoformat, required=True)
    requisition.add_argument("--required-date", type=date.fromisoformat, required=True)
    requisition.add_argument("--facility-id", type=int, required=True)
    requisition.add_argument("--item-code", required=True)
    requisition.add_argument("--quantity", type=Decimal, required=True)
    requisition.add_argument("--priority", choices=["low", "normal", "high", "critical"], default="normal")
    requisition.add_argument("--reason", required=True)
    requisition.add_argument("--originating-reference")
    for command_name in ("create-demonstration-requisitions", "select-procurement-suppliers",
                         "generate-purchase-orders"):
        command_parser = sub.add_parser(command_name)
        command_parser.add_argument("--run", required=True)
        if command_name == "select-procurement-suppliers":
            command_parser.add_argument("--procurement-config")
            command_parser.add_argument("--override", action="append", default=[],
                                        metavar="REQUISITION:SUPPLIER:REASON")
    cancel_po = sub.add_parser("cancel-purchase-order-line")
    cancel_po.add_argument("--run", required=True)
    cancel_po.add_argument("--line", required=True)
    cancel_po.add_argument("--quantity", type=Decimal, required=True)
    cancel_po.add_argument("--date", type=date.fromisoformat, required=True)
    cancel_po.add_argument("--idempotency-key", required=True)
    cancel_po.add_argument("--reason", required=True)
    for command_name in ("simulate-procurement-deliveries", "process-procurement-receipts"):
        command_parser = sub.add_parser(command_name)
        command_parser.add_argument("--run", required=True)
        command_parser.add_argument("--through", type=date.fromisoformat, required=True)
    procurement_report = sub.add_parser("procurement-report")
    procurement_report.add_argument("--run", required=True)
    procurement_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    procurement_performance = sub.add_parser("supplier-performance-report")
    procurement_performance.add_argument("--run", required=True)
    procurement_performance.add_argument("--as-of", type=date.fromisoformat, required=True)
    procurement_compare = sub.add_parser("compare-procurement-strategies")
    procurement_compare.add_argument("--runs", nargs="+", required=True)
    procurement_compare.add_argument("--as-of", type=date.fromisoformat, required=True)
    procurement_export = sub.add_parser("export-procurement")
    procurement_export.add_argument("--run", required=True)
    procurement_export.add_argument("--as-of", type=date.fromisoformat, required=True)
    procurement_export.add_argument("--output", required=True)
    procurement_demo = sub.add_parser("run-procurement-demo")
    procurement_demo.add_argument("--economic-run", required=True)
    procurement_demo.add_argument("--run-prefix", default="procurement-demo")
    procurement_demo.add_argument("--procurement-config")
    mrp_config = sub.add_parser("validate-mrp-config")
    mrp_config.add_argument("--mrp-config")
    mrp_plan = sub.add_parser("plan-mrp")
    mrp_plan.add_argument("--run", required=True)
    mrp_plan.add_argument("--order-run", required=True)
    mrp_plan.add_argument("--credit-run", required=True)
    mrp_plan.add_argument("--inventory-run", required=True)
    mrp_plan.add_argument("--procurement-run")
    mrp_plan.add_argument("--execution-run", help="Existing execution branch whose released commitments are carried forward")
    mrp_plan.add_argument("--as-of", type=date.fromisoformat, required=True)
    mrp_plan.add_argument("--horizon", type=date.fromisoformat, required=True)
    mrp_plan.add_argument("--mrp-config")
    mrp_report_parser = sub.add_parser("mrp-report")
    mrp_report_parser.add_argument("--run", required=True)
    mrp_release = sub.add_parser("release-mrp-requisitions")
    mrp_release.add_argument("--run", required=True)
    mrp_release.add_argument("--procurement-run", required=True)
    mrp_release.add_argument("--release-date", type=date.fromisoformat, required=True)
    mrp_compare = sub.add_parser("compare-mrp-runs")
    mrp_compare.add_argument("--runs", nargs="+", required=True)
    mrp_export = sub.add_parser("export-mrp")
    mrp_export.add_argument("--run", required=True)
    mrp_export.add_argument("--output-prefix", required=True)
    mrp_demo = sub.add_parser("run-mrp-demo")
    mrp_demo.add_argument("--order-run", default="phase3b6-demo-orders-base")
    mrp_demo.add_argument("--credit-run", default="phase3b6-demo-credit-base")
    mrp_demo.add_argument("--economic-run", default="phase3b6-demo-economics")
    mrp_demo.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 3, 31))
    mrp_demo.add_argument("--horizon", type=date.fromisoformat, default=date(2026, 6, 30))
    mrp_demo.add_argument("--run-prefix", default="phase3c3-mrp-demo")
    mrp_demo.add_argument("--mrp-config")
    schedule_config = sub.add_parser("validate-scheduling-config")
    schedule_config.add_argument("--scheduling-config")
    schedule = sub.add_parser("schedule-production")
    schedule.add_argument("--run", required=True)
    schedule.add_argument("--mrp-run", required=True)
    schedule.add_argument("--execution-run")
    schedule.add_argument("--as-of", type=date.fromisoformat, required=True)
    schedule.add_argument("--horizon", type=date.fromisoformat, required=True)
    schedule.add_argument("--policy", choices=[
        "earliest_due_date", "commercial_priority", "bottleneck_aware",
    ], default="earliest_due_date")
    schedule.add_argument("--scheduling-config")
    schedule.add_argument("--additional-machine", action="append", default=[],
                          metavar="WORK_CENTRE:COUNT")
    schedule.add_argument("--additional-labour", action="append", default=[],
                          metavar="FACILITY_CODE:HOURS_PER_WEEK")
    schedule.add_argument("--machine-availability", type=Decimal, default=Decimal(1))
    schedule_report_parser = sub.add_parser("production-schedule-report")
    schedule_report_parser.add_argument("--run", required=True)
    schedule_validate = sub.add_parser("validate-production-schedule")
    schedule_validate.add_argument("--run", required=True)
    schedule_compare = sub.add_parser("compare-production-schedules")
    schedule_compare.add_argument("--runs", nargs="+", required=True)
    schedule_export = sub.add_parser("export-production-schedule")
    schedule_export.add_argument("--run", required=True)
    schedule_export.add_argument("--output-prefix", required=True)
    schedule_demo = sub.add_parser("run-scheduling-demo")
    schedule_demo.add_argument("--mrp-run", required=True)
    schedule_demo.add_argument("--as-of", type=date.fromisoformat, required=True)
    schedule_demo.add_argument("--horizon", type=date.fromisoformat, required=True)
    schedule_demo.add_argument("--run-prefix", default="phase3c4-schedule")
    schedule_demo.add_argument("--post-receipt-mrp-run")
    schedule_demo.add_argument("--scheduling-config")
    schedule_completion_demo = sub.add_parser("run-scheduling-completion-demo")
    schedule_completion_demo.add_argument("--mrp-a", required=True)
    schedule_completion_demo.add_argument("--mrp-b", required=True)
    schedule_completion_demo.add_argument("--mrp-c", required=True)
    schedule_completion_demo.add_argument("--post-receipt-mrp-run", required=True)
    schedule_completion_demo.add_argument("--as-of", type=date.fromisoformat, required=True)
    schedule_completion_demo.add_argument("--horizon", type=date.fromisoformat, required=True)
    schedule_completion_demo.add_argument("--run-prefix", default="phase3c4-schedule-review")
    schedule_completion_demo.add_argument("--scheduling-config")
    execution_config = sub.add_parser("validate-production-release-config")
    execution_config.add_argument("--execution-config")
    execution_run = sub.add_parser("create-production-execution-run")
    execution_run.add_argument("--run", required=True)
    execution_run.add_argument("--schedule-run", required=True)
    execution_run.add_argument("--inventory-run")
    execution_run.add_argument("--as-of", type=date.fromisoformat)
    execution_run.add_argument("--horizon", type=date.fromisoformat)
    execution_run.add_argument("--release-policy", choices=[
        "earliest_planned_start", "earliest_customer_due_date", "commercial_priority",
    ])
    execution_run.add_argument("--release-window-days", type=int)
    execution_run.add_argument("--execution-config")
    execution_revision = sub.add_parser("create-production-plan-revision")
    execution_revision.add_argument("--run", required=True)
    execution_revision.add_argument("--mrp-run", required=True)
    execution_revision.add_argument("--schedule-run", required=True)
    execution_revision.add_argument("--effective-date", type=date.fromisoformat, required=True)
    for command_name in ("generate-production-orders", "production-order-report",
                         "batch-material-requirements", "blocked-production-orders",
                         "production-material-reservations", "validate-production-release",
                         "production-plan-revision-report"):
        command_parser = sub.add_parser(command_name)
        command_parser.add_argument("--run", required=True)
        if command_name != "generate-production-orders":
            command_parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    release_orders = sub.add_parser("release-production-orders")
    release_orders.add_argument("--run", required=True)
    release_orders.add_argument("--as-of", type=date.fromisoformat, required=True)
    release_orders.add_argument("--order", action="append", default=[])
    cancel_production_order = sub.add_parser("cancel-production-order")
    cancel_production_order.add_argument("--run", required=True)
    cancel_production_order.add_argument("--order", required=True)
    cancel_production_order.add_argument("--as-of", type=date.fromisoformat, required=True)
    cancel_production_order.add_argument("--reason", required=True)
    execution_export = sub.add_parser("export-production-execution")
    execution_export.add_argument("--run", required=True)
    execution_export.add_argument("--as-of", type=date.fromisoformat, required=True)
    execution_export.add_argument("--output-prefix", required=True)
    execution_demo = sub.add_parser("run-production-release-demo")
    execution_demo.add_argument("--schedule-a", required=True)
    execution_demo.add_argument("--schedule-b", required=True)
    execution_demo.add_argument("--schedule-c", required=True)
    execution_demo.add_argument("--as-of", type=date.fromisoformat, required=True)
    execution_demo.add_argument("--run-prefix", default="phase3c5a-execution")
    execution_demo.add_argument("--execution-config")
    execution_event = sub.add_parser("record-production-operation-event")
    execution_event.add_argument("--run", required=True)
    execution_event.add_argument("--order", required=True)
    execution_event.add_argument("--operation-sequence", type=int, required=True)
    execution_event.add_argument("--event-type", choices=[
        "started", "progress", "suspended", "resumed", "completed",
        "cancelled", "reversal",
    ], required=True)
    execution_event.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    execution_event.add_argument("--idempotency-key", required=True)
    execution_event.add_argument("--quantity", type=Decimal)
    execution_event.add_argument("--machine-hours", type=Decimal)
    execution_event.add_argument("--labour-hours", type=Decimal)
    execution_event.add_argument("--source", default="operator")
    execution_event.add_argument("--source-reference")
    execution_event.add_argument("--reason", default="")
    execution_event.add_argument("--reverses-event-id", type=int)
    outsourced_job = sub.add_parser("register-outsourced-processing-job")
    outsourced_job.add_argument("--run", required=True)
    outsourced_job.add_argument("--order", required=True)
    outsourced_job.add_argument("--operation-sequence", type=int, required=True)
    outsourced_job.add_argument("--supplier-id", type=int, required=True)
    outsourced_job.add_argument("--external-reference", required=True)
    outsourced_job.add_argument("--authorized-input-quantity", type=Decimal, required=True)
    outsourced_job.add_argument("--quantity-unit", required=True)
    outsourced_job.add_argument("--purchase-order-line-id", type=int)
    outsourced_job.add_argument("--source", default="operator")
    outsourced_event = sub.add_parser("record-outsourced-processing-event")
    outsourced_event.add_argument("--run", required=True)
    outsourced_event.add_argument("--order", required=True)
    outsourced_event.add_argument("--operation-sequence", type=int, required=True)
    outsourced_event.add_argument("--event-type", choices=[
        "handoff", "supplier_started", "returned", "suspended",
        "resumed", "completed", "cancelled", "reversal",
    ], required=True)
    outsourced_event.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    outsourced_event.add_argument("--idempotency-key", required=True)
    outsourced_event.add_argument("--outsourced-job-reference", required=True)
    outsourced_event.add_argument("--quantity", type=Decimal)
    outsourced_event.add_argument("--source", default="operator")
    outsourced_event.add_argument("--source-reference")
    outsourced_event.add_argument("--reason", default="")
    outsourced_event.add_argument("--reverses-event-id", type=int)
    quality_event = sub.add_parser("record-operation-quality-disposition")
    quality_event.add_argument("--run", required=True)
    quality_event.add_argument("--order", required=True)
    quality_event.add_argument("--operation-sequence", type=int, required=True)
    quality_event.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    quality_event.add_argument("--idempotency-key", required=True)
    quality_event.add_argument("--quantity", type=Decimal, required=True)
    quality_event.add_argument("--disposition", choices=["accepted", "rejected"], required=True)
    quality_event.add_argument("--source", default="quality")
    quality_event.add_argument("--source-reference")
    quality_event.add_argument("--outsourced-job-reference")
    execution_evidence_report = sub.add_parser("production-operation-execution-report")
    execution_evidence_report.add_argument("--run", required=True)
    execution_evidence_report.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    material_issue = sub.add_parser("issue-production-material")
    material_issue.add_argument("--run", required=True)
    material_issue.add_argument("--order", required=True)
    material_issue.add_argument("--requirement-sequence", type=int, required=True)
    material_issue.add_argument("--quantity", type=Decimal, required=True)
    material_issue.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    material_issue.add_argument("--idempotency-key", required=True)
    material_issue.add_argument("--source-reference")
    material_issue.add_argument("--reason", required=True)
    material_event = sub.add_parser("record-production-material-event")
    material_event.add_argument("--run", required=True)
    material_event.add_argument("--order", required=True)
    material_event.add_argument("--issue-event-id", type=int, required=True)
    material_event.add_argument("--event-type", choices=[
        "consumed", "returned", "external_handoff", "external_return",
        "external_consumed",
    ], required=True)
    material_event.add_argument("--quantity", type=Decimal, required=True)
    material_event.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    material_event.add_argument("--idempotency-key", required=True)
    material_event.add_argument("--disposition", choices=[
        "serviceable", "quarantined", "accepted", "rejected",
    ])
    material_event.add_argument("--outsourced-job-reference")
    material_event.add_argument("--quarantine-location")
    material_event.add_argument("--source-reference")
    material_event.add_argument("--reason", required=True)
    material_reversal = sub.add_parser("reverse-production-material-event")
    material_reversal.add_argument("--run", required=True)
    material_reversal.add_argument("--order", required=True)
    material_reversal.add_argument("--material-event-id", type=int, required=True)
    material_reversal.add_argument("--effective-at", type=datetime.fromisoformat, required=True)
    material_reversal.add_argument("--idempotency-key", required=True)
    material_reversal.add_argument("--source-reference")
    material_reversal.add_argument("--reason", required=True)
    material_report = sub.add_parser("production-material-reconciliation-report")
    material_report.add_argument("--run", required=True)
    material_report.add_argument("--as-of", type=date.fromisoformat, required=True)
    material_report.add_argument("--order")
    material_validation = sub.add_parser("validate-production-materials")
    material_validation.add_argument("--run", required=True)
    material_validation.add_argument("--as-of", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "init-db":
            initialize_database(args.database_url)
            print("Database migrated to head.")
            return 0
        if args.command == "economic-ensemble":
            econ = load_economic_config(args.economic_config)
            print(json.dumps(ensemble_diagnostics(econ, start_seed=args.start_seed, count=args.count,
                                                   start=args.start, end=args.end), indent=2, allow_nan=False))
            return 0
        if args.command == "validate-pricing":
            config = load_pricing_config(args.pricing_config)
            print(f"Pricing configuration valid: {config.version}")
            return 0
        if args.command == "validate-quotations":
            config = load_quotation_config(args.quotation_config)
            print(f"Quotation configuration valid: {config.version}")
            return 0
        if args.command == "validate-credit-config":
            config = load_credit_config(args.credit_config)
            print(f"Credit configuration valid: {config.version}")
            return 0
        if args.command == "validate-commercial-events":
            config = load_commercial_event_config(args.event_config)
            print(f"Commercial event configuration valid: {config.version}")
            return 0
        if args.command == "validate-procurement-config":
            config = load_procurement_config(args.procurement_config)
            print(f"Procurement configuration valid: {config.version}")
            return 0
        if args.command == "validate-mrp-config":
            config = load_mrp_config(args.mrp_config)
            print(f"MRP configuration valid: {config.version}")
            return 0
        if args.command == "validate-scheduling-config":
            config = load_scheduling_config(args.scheduling_config)
            print(f"Scheduling configuration valid: {config.version}")
            return 0
        if args.command == "validate-production-release-config":
            config = load_execution_config(args.execution_config)
            print(f"Production release configuration valid: {config.version}")
            return 0
        scheduling_commands = {
            "schedule-production", "production-schedule-report",
            "validate-production-schedule", "compare-production-schedules", "export-production-schedule",
            "run-scheduling-demo", "run-scheduling-completion-demo",
        }
        if args.command in scheduling_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "schedule-production":
                        def parse_pairs(values: list[str], value_type):
                            parsed = {}
                            for value in values:
                                key, separator, raw = value.partition(":")
                                if not separator or not key or not raw or key in parsed:
                                    raise ValueError(f"invalid or duplicate override: {value}")
                                parsed[key] = value_type(raw)
                            return parsed

                        overrides = CapacityOverrides(
                            additional_machines=parse_pairs(args.additional_machine, int),
                            additional_labour_hours_per_week_by_facility=parse_pairs(
                                args.additional_labour, Decimal,
                            ),
                            machine_availability_multiplier=args.machine_availability,
                        )
                        result = schedule_production(
                            session, args.run, args.mrp_run, args.as_of, args.horizon,
                            policy=args.policy,
                            config=load_scheduling_config(args.scheduling_config),
                            overrides=overrides,
                            execution_run_name=args.execution_run,
                        )
                    elif args.command == "production-schedule-report":
                        result = schedule_report(session, args.run)
                    elif args.command == "validate-production-schedule":
                        schedule = session.scalar(select(SchedulingRun).where(
                            SchedulingRun.name == args.run
                        ))
                        if schedule is None:
                            raise ValueError(f"schedule run not found: {args.run}")
                        result = validate_schedule(session, schedule.id)
                    elif args.command == "compare-production-schedules":
                        result = compare_schedules(session, args.runs)
                    elif args.command == "export-production-schedule":
                        result = export_schedule(session, args.run, args.output_prefix)
                    elif args.command == "run-scheduling-demo":
                        result = run_scheduling_demonstration(
                            session, args.mrp_run, args.as_of, args.horizon,
                            args.run_prefix,
                            post_receipt_mrp_run_name=args.post_receipt_mrp_run,
                            config=load_scheduling_config(args.scheduling_config),
                        )
                    else:
                        result = run_scheduling_completion_demonstration(
                            session,
                            {"A": args.mrp_a, "B": args.mrp_b, "C": args.mrp_c},
                            args.post_receipt_mrp_run,
                            args.as_of,
                            args.horizon,
                            args.run_prefix,
                            config=load_scheduling_config(args.scheduling_config),
                        )
                    print(json.dumps(result, indent=2, default=str, allow_nan=False))
                    if args.command == "validate-production-schedule" and not result["valid"]:
                        return 1
                    return 0
            finally:
                engine.dispose()
        execution_commands = {
            "create-production-execution-run", "create-production-plan-revision",
            "generate-production-orders",
            "production-order-report", "batch-material-requirements",
            "blocked-production-orders", "production-material-reservations",
            "production-plan-revision-report",
            "release-production-orders", "cancel-production-order",
            "validate-production-release", "export-production-execution",
            "run-production-release-demo",
            "record-production-operation-event",
            "register-outsourced-processing-job",
            "record-outsourced-processing-event",
            "record-operation-quality-disposition",
            "production-operation-execution-report",
            "issue-production-material",
            "record-production-material-event",
            "reverse-production-material-event",
            "production-material-reconciliation-report",
            "validate-production-materials",
        }
        if args.command in execution_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "create-production-execution-run":
                        result = create_execution_run(
                            session, args.run, args.schedule_run,
                            inventory_run_key=args.inventory_run,
                            as_of=args.as_of,
                            horizon=args.horizon,
                            config=load_execution_config(args.execution_config),
                            release_policy=args.release_policy,
                            release_window_days=args.release_window_days,
                        )
                    elif args.command == "create-production-plan-revision":
                        result = create_execution_plan_revision(
                            session, args.run, args.mrp_run, args.schedule_run, args.effective_date,
                        )
                    elif args.command == "generate-production-orders":
                        result = generate_production_orders(session, args.run)
                    elif args.command == "record-production-operation-event":
                        result = record_operation_execution_event(
                            session, args.run, args.order, args.operation_sequence,
                            args.event_type, args.effective_at, args.idempotency_key,
                            quantity=args.quantity,
                            actual_machine_hours=args.machine_hours,
                            actual_labour_hours=args.labour_hours,
                            source=args.source,
                            source_reference=args.source_reference,
                            reason=args.reason,
                            reverses_event_id=args.reverses_event_id,
                        )
                    elif args.command == "register-outsourced-processing-job":
                        result = register_outsourced_processing_job(
                            session, args.run, args.order, args.operation_sequence,
                            args.supplier_id, args.external_reference,
                            args.authorized_input_quantity, args.quantity_unit,
                            purchase_order_line_id=args.purchase_order_line_id,
                            source=args.source,
                        )
                    elif args.command == "record-outsourced-processing-event":
                        result = record_operation_execution_event(
                            session, args.run, args.order, args.operation_sequence,
                            args.event_type, args.effective_at, args.idempotency_key,
                            quantity=args.quantity,
                            source=args.source,
                            source_reference=args.source_reference,
                            reason=args.reason,
                            outsourced_job_reference=args.outsourced_job_reference,
                            reverses_event_id=args.reverses_event_id,
                        )
                    elif args.command == "record-operation-quality-disposition":
                        result = record_operation_execution_event(
                            session, args.run, args.order, args.operation_sequence,
                            "quality_disposition", args.effective_at,
                            args.idempotency_key, quantity=args.quantity,
                            quality_disposition=args.disposition,
                            source=args.source,
                            source_reference=args.source_reference,
                            outsourced_job_reference=args.outsourced_job_reference,
                        )
                    elif args.command == "production-operation-execution-report":
                        result = production_operation_execution_report(
                            session, args.run, args.as_of,
                        )
                    elif args.command == "issue-production-material":
                        result = issue_production_material(
                            session, args.run, args.order,
                            args.requirement_sequence, args.quantity,
                            args.effective_at, args.idempotency_key,
                            source_reference=args.source_reference,
                            reason=args.reason,
                        )
                    elif args.command == "record-production-material-event":
                        result = record_production_material_event(
                            session, args.run, args.order, args.issue_event_id,
                            args.event_type, args.quantity, args.effective_at,
                            args.idempotency_key,
                            disposition=args.disposition,
                            outsourced_job_reference=args.outsourced_job_reference,
                            quarantine_location_code=args.quarantine_location,
                            source_reference=args.source_reference,
                            reason=args.reason,
                        )
                    elif args.command == "reverse-production-material-event":
                        result = reverse_production_material_event(
                            session, args.run, args.order,
                            args.material_event_id, args.effective_at,
                            args.idempotency_key, args.reason,
                            source_reference=args.source_reference,
                        )
                    elif args.command == "production-material-reconciliation-report":
                        result = manufacturing_material_reconciliation_report(
                            session, args.run, args.as_of,
                            order_reference=args.order,
                        )
                    elif args.command == "validate-production-materials":
                        result = validate_manufacturing_materials(
                            session, args.run, args.as_of,
                        )
                    elif args.command in {
                        "production-order-report", "batch-material-requirements",
                        "blocked-production-orders", "production-material-reservations",
                        "production-plan-revision-report",
                    }:
                        result = production_execution_report(session, args.run, args.as_of)
                        if args.command == "production-plan-revision-report":
                            result = {
                                "run": result["run"],
                                "as_of": result["as_of"],
                                "active_revision_number": result["active_revision_number"],
                                "plan_revisions": result["plan_revisions"],
                                "plan_revision_events": result["plan_revision_events"],
                            }
                        elif args.command == "batch-material-requirements":
                            result = {
                                "run": result["run"],
                                "as_of": result["as_of"],
                                "requirements": result["material_requirements"],
                            }
                        elif args.command == "blocked-production-orders":
                            result = {
                                "run": result["run"],
                                "as_of": result["as_of"],
                                "blocked_orders": result["blocked_orders"],
                            }
                        elif args.command == "production-material-reservations":
                            result = {
                                "run": result["run"],
                                "as_of": result["as_of"],
                                "reservations": result["reservation_links"],
                            }
                    elif args.command == "release-production-orders":
                        result = release_production_orders(
                            session, args.run, args.as_of,
                            order_references=args.order or None,
                        )
                    elif args.command == "cancel-production-order":
                        result = cancel_released_production_order(
                            session, args.run, args.order, args.as_of, args.reason,
                        )
                    elif args.command == "validate-production-release":
                        result = validate_production_execution(session, args.run, args.as_of)
                    elif args.command == "export-production-execution":
                        result = export_production_execution(
                            session, args.run, args.as_of, args.output_prefix,
                        )
                    else:
                        result = run_production_release_demonstration(
                            session,
                            {"A": args.schedule_a, "B": args.schedule_b, "C": args.schedule_c},
                            args.as_of,
                            args.run_prefix,
                            load_execution_config(args.execution_config),
                        )
                    print(json.dumps(result, indent=2, default=str, allow_nan=False))
                    if args.command == "validate-production-release" and not result["valid"]:
                        return 1
                    if args.command == "run-production-release-demo" and not result["valid"]:
                        return 1
                    return 0
            finally:
                engine.dispose()
        mrp_commands = {
            "plan-mrp", "mrp-report", "release-mrp-requisitions",
            "compare-mrp-runs", "export-mrp", "run-mrp-demo",
        }
        if args.command in mrp_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "plan-mrp":
                        result = plan_mrp(
                            session, args.run, args.order_run, args.credit_run,
                            args.inventory_run, args.as_of, args.horizon,
                            procurement_run_name=args.procurement_run,
                            execution_run_name=args.execution_run,
                            config=load_mrp_config(args.mrp_config),
                        )
                    elif args.command == "mrp-report":
                        result = mrp_report(session, args.run)
                    elif args.command == "release-mrp-requisitions":
                        result = release_mrp_requisitions(
                            session, args.run, args.procurement_run, args.release_date,
                        )
                    elif args.command == "compare-mrp-runs":
                        result = compare_mrp_runs(session, args.runs)
                    elif args.command == "export-mrp":
                        result = export_mrp(session, args.run, args.output_prefix)
                    else:
                        from enterprisesim.mrp.demo import run_mrp_demonstration
                        result = run_mrp_demonstration(
                            session, load_config(args.config).name, args.order_run,
                            args.credit_run, args.economic_run, args.as_of, args.horizon,
                            args.run_prefix, load_mrp_config(args.mrp_config),
                        )
                    print(json.dumps(result, indent=2, default=str, allow_nan=False))
                    return 0
            finally:
                engine.dispose()
        procurement_commands = {
            "create-inventory-run", "seed-supplier-profiles", "supplier-profile-report", "create-procurement-run",
            "create-procurement-requisition", "create-demonstration-requisitions",
            "select-procurement-suppliers", "generate-purchase-orders",
            "cancel-purchase-order-line", "simulate-procurement-deliveries",
            "process-procurement-receipts", "procurement-report", "supplier-performance-report",
            "compare-procurement-strategies", "export-procurement", "run-procurement-demo",
        }
        if args.command in procurement_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    procurement_config = load_procurement_config(
                        getattr(args, "procurement_config", None)
                    )
                    if args.command == "seed-supplier-profiles":
                        result = seed_supplier_commercial_profiles(session, load_config(args.config).name,
                                                                   procurement_config)
                    elif args.command == "create-inventory-run":
                        result = {"inventory_run_id": create_inventory_run(
                            session, load_config(args.config).name, args.run, args.start,
                            args.run_type, args.end,
                        )}
                    elif args.command == "supplier-profile-report":
                        result = supplier_profile_report(session, load_config(args.config).name)
                    elif args.command == "create-procurement-run":
                        result = create_procurement_run(
                            session, load_config(args.config).name, args.run, args.inventory_run,
                            args.economic_run, args.strategy, args.start, args.end, args.seed,
                            procurement_config,
                        )
                    elif args.command == "create-procurement-requisition":
                        result = {"requisition_id": create_requisition(
                            session, args.run, args.reference, args.request_date, args.required_date,
                            args.facility_id, args.item_code, args.quantity, args.priority, args.reason,
                            args.originating_reference,
                        )}
                    elif args.command == "create-demonstration-requisitions":
                        result = create_demonstration_requisitions(session, args.run)
                    elif args.command == "select-procurement-suppliers":
                        overrides = {}
                        for item in args.override:
                            parts = item.split(":", 2)
                            if len(parts) != 3 or not all(parts):
                                raise ValueError("override must be REQUISITION:SUPPLIER:REASON")
                            overrides[parts[0]] = (parts[1], parts[2])
                        result = select_suppliers(session, args.run, procurement_config, overrides)
                    elif args.command == "generate-purchase-orders":
                        result = generate_purchase_orders(session, args.run)
                    elif args.command == "cancel-purchase-order-line":
                        result = {"event_id": cancel_purchase_order_line(
                            session, args.run, args.line, args.quantity, args.date,
                            args.idempotency_key, args.reason,
                        )}
                    elif args.command == "simulate-procurement-deliveries":
                        result = simulate_deliveries(session, args.run, args.through)
                    elif args.command == "process-procurement-receipts":
                        result = process_goods_receipts(session, args.run, args.through)
                    elif args.command == "procurement-report":
                        result = procurement_snapshot(session, args.run, args.as_of)
                    elif args.command == "supplier-performance-report":
                        result = supplier_performance_report(session, args.run, args.as_of)
                    elif args.command == "compare-procurement-strategies":
                        result = compare_procurement_strategies(session, args.runs, args.as_of)
                    elif args.command == "export-procurement":
                        count = export_procurement(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} procurement orders to {args.output}.")
                        return 0
                    else:
                        result = run_procurement_demonstration(
                            session, load_config(args.config).name, args.economic_run,
                            args.run_prefix, procurement_config,
                        )
                    print(json.dumps(result, indent=2, default=str, allow_nan=False))
                    return 0
            finally:
                engine.dispose()
        event_report_commands = {
            "customer-state-report", "commercial-events", "export-commercial-events",
            "compare-commercial-events",
        }
        if args.command in event_report_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "customer-state-report":
                        result = customer_state_report(session, args.run, args.as_of)
                        print(json.dumps(result, indent=2))
                    elif args.command == "commercial-events":
                        print(json.dumps(event_rows(session, args.run, args.as_of), indent=2))
                    elif args.command == "export-commercial-events":
                        count = export_events(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} commercial events.")
                    else:
                        result = compare_event_scenarios(
                            session, args.baseline_demand, args.event_demand,
                            args.baseline_quotation, args.event_quotation,
                            args.baseline_order, args.event_order,
                            args.baseline_credit, args.event_credit, args.as_of,
                        )
                        print(json.dumps(result, indent=2, allow_nan=False))
                return 0
            finally:
                engine.dispose()
        credit_commands = {
            "generate-credit-snapshot", "assess-credit", "reassess-credit", "credit-summary",
            "customer-credit-exposure", "credit-reservations", "compare-credit-policies",
            "compare-credit-profiles", "manual-credit-override", "export-credit-decisions",
            "export-customer-exposures", "export-credit-reservations", "export-credit-events",
            "export-credit-overrides",
        }
        if args.command in credit_commands:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "generate-credit-snapshot":
                        company_name = args.company or load_config(args.config).name
                        result = generate_demonstration_snapshot(
                            session, company_name, args.name, args.date, args.profile,
                            args.reference_amount_gbp, load_credit_config(args.credit_config))
                        print(json.dumps(result, indent=2))
                    elif args.command == "assess-credit":
                        result = assess_credit(
                            session, args.order_run, args.snapshot, args.run, args.policy,
                            args.as_of, load_credit_config(args.credit_config))
                        print(json.dumps(result, indent=2))
                    elif args.command == "reassess-credit":
                        run = session.scalar(select(CreditRun).where(CreditRun.name == args.run))
                        if run is None:
                            raise ValueError(f"credit run not found: {args.run}")
                        order_run = session.get(OrderRun, run.order_run_id)
                        snapshot = session.get(CreditExposureSnapshot, run.snapshot_id)
                        if order_run is None or snapshot is None:
                            raise ValueError("credit run inputs are missing")
                        order_run_name, snapshot_name, policy_name, run_name = (
                            order_run.name, snapshot.name, run.policy_name, run.name)
                        session.commit()
                        result = assess_credit(
                            session, order_run_name, snapshot_name, run_name,
                            policy_name, args.as_of, load_credit_config(args.credit_config), reassess=True)
                        print(json.dumps(result, indent=2))
                    elif args.command == "credit-summary":
                        print(json.dumps(credit_summary(session, args.run, args.as_of), indent=2))
                    elif args.command == "customer-credit-exposure":
                        print(json.dumps(customer_exposure_report(session, args.run, args.as_of), indent=2))
                    elif args.command == "credit-reservations":
                        print(json.dumps(reservation_rows(session, args.run, args.as_of), indent=2))
                    elif args.command == "compare-credit-policies":
                        result = compare_credit_policies(
                            session, args.order_run, args.snapshot, args.as_of,
                            args.policies, args.run_prefix, load_credit_config(args.credit_config))
                        print(json.dumps(result, indent=2))
                    elif args.command == "compare-credit-profiles":
                        result = compare_exposure_profiles(
                            session, args.order_run, args.snapshots, args.as_of,
                            args.policy, args.run_prefix, load_credit_config(args.credit_config))
                        print(json.dumps(result, indent=2))
                    elif args.command == "manual-credit-override":
                        result = add_manual_override(
                            session, args.run, args.order, args.status, args.date,
                            args.authorized_by, args.reason)
                        print(json.dumps(result, indent=2))
                    elif args.command == "export-credit-decisions":
                        count = export_credit_decisions(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} credit decisions.")
                    elif args.command == "export-customer-exposures":
                        count = export_customer_exposures(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} customer exposure rows.")
                    elif args.command == "export-credit-reservations":
                        count = export_credit_reservations(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} active credit reservations.")
                    elif args.command == "export-credit-overrides":
                        count = export_credit_overrides(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} authorised credit overrides.")
                    else:
                        count = export_credit_events(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} credit reservation events.")
                return 0
            finally:
                engine.dispose()
        if args.command in {"generate-orders", "order-summary", "backlog-report", "order-intake-report",
                            "backlog-capacity", "cancel-order", "export-sales-orders", "export-order-lines",
                            "export-order-events", "compare-order-strategies"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "generate-orders":
                        result = generate_orders(session, args.quotation_run, args.run, args.created_through)
                        print(json.dumps(result, indent=2))
                    elif args.command in {"order-summary", "backlog-report", "order-intake-report"}:
                        print(json.dumps(backlog_summary(session, args.run, args.as_of), indent=2))
                    elif args.command == "backlog-capacity":
                        print(json.dumps(capacity_exposure(session, args.run, args.as_of), indent=2))
                    elif args.command == "cancel-order":
                        cancel_order_line(session, args.run, args.order, args.sku, args.date,
                                          args.quantity, args.reason)
                        print("Sales order line cancellation recorded.")
                    elif args.command == "export-sales-orders":
                        count = export_orders(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} sales orders.")
                    elif args.command == "export-order-lines":
                        count = export_order_lines(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} sales order lines.")
                    elif args.command == "export-order-events":
                        count = export_order_events(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} sales order lifecycle events.")
                    else:
                        result = compare_order_strategies(
                            session, args.reference_run, args.higher_run, args.start_seed, args.count)
                        print(json.dumps(result, indent=2, allow_nan=False))
                return 0
            finally:
                engine.dispose()
        if args.command in {
            "seed-opening-inventory", "reconcile-opening-inventory", "inventory-balance",
            "inventory-locations", "inventory-valuation", "inventory-wip", "export-inventory",
        }:
            config = load_config(args.config)
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "seed-opening-inventory":
                        result = seed_opening_inventory(session, config.name)
                        print(json.dumps(result, indent=2))
                    elif args.command == "reconcile-opening-inventory":
                        print(json.dumps(reconcile_opening_inventory(session, config.name), indent=2))
                    elif args.command == "inventory-balance":
                        print(json.dumps(inventory_balance_report(session, args.run, args.as_of), indent=2))
                    elif args.command == "inventory-locations":
                        print(json.dumps(inventory_location_report(session), indent=2))
                    elif args.command == "inventory-valuation":
                        print(json.dumps(inventory_valuation_report(session, args.run, args.as_of), indent=2))
                    elif args.command == "inventory-wip":
                        print(json.dumps(inventory_wip_report(session, args.run, args.as_of), indent=2))
                    else:
                        count = export_inventory(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} inventory location rows to {args.output}.")
                return 0
            finally:
                engine.dispose()
        if args.command in {"generate-quotations", "simulate-quotations", "quotation-summary",
                            "export-quotations", "withdraw-quotation", "compare-quotation-strategies"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "generate-quotations":
                        run_id = generate_quotations(session, args.pricing_run, args.run, args.horizon,
                                                     load_quotation_config(args.quotation_config))
                        print(f"Created quotation run {args.run} (id {run_id}).")
                    elif args.command == "simulate-quotations":
                        count = simulate_conversion(session, args.run, args.seed)
                        print(f"Simulated {count} quotations.")
                    elif args.command == "quotation-summary":
                        print(json.dumps(quotation_summary(session, args.run, args.as_of), indent=2))
                    elif args.command == "export-quotations":
                        count = export_quotations(session, args.run, args.as_of, args.output)
                        print(f"Exported {count} quotations.")
                    elif args.command == "compare-quotation-strategies":
                        print(json.dumps(compare_strategies(session, args.runs, args.start_seed, args.count), indent=2))
                    else:
                        with session.begin():
                            run = checked_quotation_run(session, args.run)
                            if run.state != "generated" or args.date > run.horizon:
                                raise ValueError("withdrawals must precede conversion and fall within the horizon")
                            quote = session.scalar(select(Quotation).where(Quotation.run_id == run.id,
                                                                          Quotation.reference == args.quotation))
                            if quote is None:
                                raise ValueError("quotation not found")
                            transition(session, quote, "withdrawn", args.date, args.reason)
                        print("Quotation withdrawn.")
                return 0
            finally:
                engine.dispose()
        if args.command in {"price-demand", "pricing-summary", "export-pricing", "compare-pricing", "demand-sensitivity"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "price-demand":
                        run_id = run_pricing(session, args.demand_run, args.run, load_pricing_config(args.pricing_config))
                        print(f"Saved indicative pricing run {args.run} (id {run_id}).")
                    elif args.command == "pricing-summary":
                        print(json.dumps(pricing_report(session, args.run, args.by), indent=2))
                    elif args.command == "export-pricing":
                        count = export_pricing(session, args.run, args.output)
                        print(f"Exported {count} pricing proposals.")
                    elif args.command == "compare-pricing":
                        from enterprisesim.commercial.pricing_reports import results
                        runs = [results(session, name)[0] for name in args.runs]
                        if len({r.demand_run_id for r in runs}) != 1:
                            raise ValueError("pricing runs must refer to the same demand dataset")
                        print(json.dumps({name: pricing_report(session, name) for name in args.runs}, indent=2))
                    else:
                        print(json.dumps(sensitivity(session, load_config(args.config).name, args.baseline,
                                                     args.recession, args.start), indent=2, allow_nan=False))
                return 0
            finally:
                engine.dispose()
        if args.command in {"reference-demand", "validate-reference-demand", "simulate-demand",
                            "generate-commercial-events", "inject-commercial-events",
                            "demand-summary", "export-demand", "compare-demand"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    name = load_config(args.config).name
                    if args.command in {"reference-demand", "validate-reference-demand"}:
                        profiles = reference_profiles(session, name, load_demand_config(args.demand_config))
                        if args.command == "reference-demand" and args.output:
                            with open(args.output, "w", encoding="utf-8", newline="") as stream:
                                writer = csv.writer(stream)
                                writer.writerow(["customer_code", "sku", "division", "region", "facility_id", "unit",
                                                 "reference_price_gbp", "annual_reference_value_gbp", "annual_reference_quantity"])
                                writer.writerows((p.customer_code, p.sku, p.division, p.region, p.facility_id, p.unit,
                                                  p.price, p.annual_value, p.annual_value / float(p.price)) for p in profiles)
                        print(json.dumps(reference_summary(profiles), indent=2, allow_nan=False))
                    elif args.command == "simulate-demand":
                        run_id = simulate_demand(session, name, args.economic_run, args.run, args.start, args.end,
                                                 args.seed, load_demand_config(args.demand_config))
                        print(f"Saved company demand run {args.run} (id {run_id}).")
                    elif args.command == "generate-commercial-events":
                        run_id = simulate_demand(
                            session, name, args.economic_run, args.run, args.start, args.end,
                            args.seed, load_demand_config(args.demand_config),
                            event_seed=args.event_seed,
                            event_config=load_commercial_event_config(args.event_config),
                        )
                        print(json.dumps({
                            "company_run": args.run, "run_id": run_id,
                            "events": event_rows(session, args.run, args.end),
                        }, indent=2))
                    elif args.command == "inject-commercial-events":
                        with open(args.events, encoding="utf-8") as stream:
                            content = json.load(stream)
                        if not isinstance(content, list):
                            raise ValueError("event injection file must contain a JSON array")
                        events = [InjectedCommercialEvent.model_validate(item) for item in content]
                        run_id = simulate_demand(
                            session, name, args.economic_run, args.run, args.start, args.end,
                            args.seed, load_demand_config(args.demand_config),
                            injected_events=events,
                            event_config=load_commercial_event_config(args.event_config),
                        )
                        print(json.dumps({
                            "company_run": args.run, "run_id": run_id,
                            "events": event_rows(session, args.run, args.end),
                        }, indent=2))
                    elif args.command == "demand-summary":
                        print(json.dumps(demand_summary(session, args.run, args.by), indent=2, allow_nan=False))
                    elif args.command == "export-demand":
                        count = export_requests(session, args.run, args.output)
                        print(f"Exported {count} purchase requests.")
                    else:
                        result = paired_ensemble(session, name, args.baseline, args.other, args.start, args.end,
                                                 args.start_seed, args.count, load_demand_config(args.demand_config))
                        print(json.dumps(result, indent=2, allow_nan=False))
                return 0
            finally:
                engine.dispose()
        if args.command in {"seed-manufacturing", "validate-master-data", "product-catalogue", "bom-cost", "work-centre-capacity", "manufacturing-feasibility", "compare-manufacturing-designs",
                            "activate-manufacturing", "active-manufacturing", "active-manufacturing-report", "standard-cost",
                            "seed-opening-receivables", "reconcile-opening-receivables", "compare-receivables-health",
                            "workforce-report", "customer-concentration", "supplier-dependencies", "export-master-data"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command in {"manufacturing-feasibility", "bom-cost", "work-centre-capacity"}:
                        print("Reference-only legacy master report; use active-manufacturing-report or standard-cost for the active design.", file=sys.stderr)
                    if args.command == "export-master-data" and args.kind in {"routings", "work-centres", "products"}:
                        print("Export contains legacy reference masters, not the selected design.", file=sys.stderr)
                    if args.command == "seed-manufacturing":
                        seed_manufacturing(session, load_config(args.config), load_manufacturing_config(args.manufacturing_config))
                        print("Manufacturing planning masters seeded.")
                    elif args.command == "activate-manufacturing":
                        result = activate(session, load_config(args.config).name, design=args.design,
                                          design_config=load_design_config(args.design_config),
                                          policy=load_policy(args.cost_policy), replace=args.replace)
                        print(json.dumps(result, indent=2))
                    elif args.command == "active-manufacturing":
                        revision, snapshot = resolve(session, load_config(args.config).name)
                        print(json.dumps({"design": snapshot.design_name, "version": revision.version,
                                          "sha256": revision.digest, "master_sha256": revision.master_digest}, indent=2))
                    elif args.command == "active-manufacturing-report":
                        report = StandardCostCalculator(session, load_config(args.config).name).annual_report()
                        print(json.dumps(report, indent=2, default=str, allow_nan=False))
                    elif args.command == "standard-cost":
                        report = StandardCostCalculator(session, load_config(args.config).name).calculate(args.sku)
                        print(json.dumps(report, indent=2, default=str, allow_nan=False))
                    elif args.command == "seed-opening-receivables":
                        seed_opening_receivables(session, load_config(args.config).name)
                        print("Synthetic opening receivables seeded.")
                    elif args.command == "reconcile-opening-receivables":
                        result = reconcile_opening(session, load_config(args.config).name)
                        print(json.dumps(result, indent=2))
                        if not result["reconciled"]:
                            return 1
                    elif args.command == "compare-receivables-health":
                        result = preview_health(session, load_config(args.config).name, load_health_config(args.health_config))
                        print(json.dumps(result, indent=2, allow_nan=False))
                    elif args.command == "validate-master-data":
                        print(json.dumps(validate_master_data(session), indent=2))
                    elif args.command == "manufacturing-feasibility":
                        print(json.dumps(feasibility_audit(session, load_config(args.config).name,
                                                           practical_utilisation=args.practical_utilisation,
                                                           working_weeks=args.working_weeks), indent=2, allow_nan=False))
                    elif args.command == "compare-manufacturing-designs":
                        result = compare_designs(session, load_config(args.config).name, load_design_config(args.design_config))
                        print(json.dumps(result, indent=2, allow_nan=False))
                    elif args.command == "product-catalogue":
                        items = session.scalars(select(ProductProfile).order_by(ProductProfile.sku)).all()
                        if not items:
                            raise ValueError("no products found; seed manufacturing data first")
                        for item in items:
                            print(f"{item.sku} | {item.description} | {item.product_type} | GBP {item.selling_price:.2f}")
                    elif args.command == "bom-cost":
                        costs = production_cost(session, args.sku)
                        print(json.dumps({key: str(value) for key, value in costs.items()}, indent=2))
                    elif args.command == "work-centre-capacity":
                        centres = session.scalars(select(WorkCentre).order_by(WorkCentre.code)).all()
                        if not centres:
                            raise ValueError("no work centres found; seed manufacturing data first")
                        for centre in centres:
                            print(f"{centre.code} | {centre.name} | {centre_capacity(centre):.2f} machine hours/year")
                    elif args.command == "workforce-report":
                        factories = session.scalars(select(FactoryProfile).order_by(FactoryProfile.code)).all()
                        if not factories:
                            raise ValueError("no factory profiles found; seed manufacturing data first")
                        for factory in factories:
                            plans = session.scalars(select(WorkforcePlan).join(CostCentre).where(CostCentre.facility_id == factory.facility_id)).all()
                            print(f"{factory.code} | {factory.location} | {sum(p.headcount for p in plans)} employees")
                    elif args.command == "customer-concentration":
                        customers = session.scalars(select(CustomerProfile).order_by(CustomerProfile.demand_weight.desc())).all()
                        if not customers:
                            raise ValueError("no customer profiles found")
                        for count in (1, 5, 10):
                            print(f"Top {count}: {sum((c.demand_weight for c in customers[:count]), Decimal(0)):.2%}")
                    elif args.command == "supplier-dependencies":
                        materials = session.scalars(select(Material).order_by(Material.code)).all()
                        if not materials:
                            raise ValueError("no materials found")
                        for material in materials:
                            suppliers = session.scalars(select(SupplierMaterial.supplier_id).where(SupplierMaterial.material_id == material.id)).all()
                            print(f"{material.code} | {material.description} | {len(suppliers)} suppliers")
                    else:
                        count = export_master_data(session, args.output, args.kind)
                        print(f"Exported {count} {args.kind} to {args.output}.")
                return 0
            finally:
                engine.dispose()
        if args.command in {"validate-economics", "list-scenarios"}:
            econ = load_economic_config(args.economic_config)
            if args.command == "validate-economics":
                print("Economic configuration valid.")
            else:
                for name, scenario in econ.scenarios.items():
                    print(f"{name}: {scenario.description}")
            return 0
        if args.command in {"simulate-economics", "import-economics", "export-economics", "diagnose-economics", "compare-economics"}:
            engine = make_engine(args.database_url)
            try:
                with Session(engine) as session:
                    if args.command == "simulate-economics":
                        econ = load_economic_config(args.economic_config)
                        seed = econ.seed if args.seed is None else args.seed
                        run_id = save_simulation(session, econ, args.scenario, args.run, seed)
                        print(f"Saved simulation {args.run} (id {run_id}, seed {seed}).")
                    elif args.command == "import-economics":
                        run_id = import_history(session, args.csv, args.run, args.missing, args.selection)
                        print(f"Imported historical replay {args.run} (id {run_id}).")
                    elif args.command == "export-economics":
                        dataset(session, args.run).to_csv(args.output, index=False)
                        print(f"Exported {args.run} to {args.output}.")
                    elif args.command == "diagnose-economics":
                        print(json.dumps(diagnostics(session, args.run), indent=2, allow_nan=False))
                    else:
                        baseline_run = get_run(session, args.baseline)
                        other_run = get_run(session, args.run)
                        if baseline_run.mode != "synthetic" or other_run.mode != "synthetic" or baseline_run.seed != other_run.seed:
                            raise ValueError("comparison requires synthetic runs with the same seed")
                        baseline_config = load_comparison_config(baseline_run.config_json)
                        other_config = load_comparison_config(other_run.config_json)
                        if baseline_config != other_config:
                            raise ValueError("comparison requires identical model parameters")
                        left = dataset(session, args.baseline).set_index("date").select_dtypes(include="number")
                        right = dataset(session, args.run).set_index("date").select_dtypes(include="number")
                        delta = right - left
                        print(json.dumps({"baseline": args.baseline, "run": args.run,
                                          "mean_difference": delta.mean().to_dict(),
                                          "max_absolute_difference": delta.abs().max().to_dict()}, indent=2))
                return 0
            finally:
                engine.dispose()
        config = load_config(args.config)
        engine = make_engine(args.database_url)
        try:
            with Session(engine) as session:
                if args.command == "seed":
                    seed_database(session, config)
                    print("Company master data and opening journal seeded.")
                    return 0
                company = session.scalar(select(Company).where(Company.name == config.name))
                if company is None:
                    raise ValueError("company not found; initialise and seed the database first")
                if args.command == "trial-balance":
                    rows = trial_balance(session, company.id, as_of=args.as_of)
                    print(f"Trial balance ({company.reporting_currency})")
                    print(f'{"Code":<6} {"Account":<35} {"Debit":>18} {"Credit":>18}')
                    for row in rows:
                        print(f"{row.code:<6} {row.name:<35} {row.debit:>18,.2f} {row.credit:>18,.2f}")
                    print(f'{"Total":<42} {sum((r.debit for r in rows), Decimal(0)):>18,.2f} {sum((r.credit for r in rows), Decimal(0)):>18,.2f}')
                else:
                    rows = opening_balance_sheet(session, company.id)
                    if not rows:
                        raise ValueError("opening journal not found")
                    print(f"Opening balance sheet at 2021-01-01 ({company.reporting_currency})")
                    for kind in ("asset", "liability", "equity"):
                        print(kind.capitalize())
                        for row in rows:
                            if row.classification == kind:
                                amount = row.debit - row.credit if kind == "asset" else row.credit - row.debit
                                print(f"  {row.code} {row.name:<35} {amount:>18,.2f}")
                        total = sum(((r.debit - r.credit if kind == "asset" else r.credit - r.debit)
                                     for r in rows if r.classification == kind), Decimal(0))
                        print(f"  Total {kind:<33} {total:>18,.2f}")
            return 0
        finally:
            engine.dispose()
    except (ValueError, OSError, SQLAlchemyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
