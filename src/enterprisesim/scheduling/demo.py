"""Matched finite-capacity scheduling policy demonstration."""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.models import (
    CostCentre,
    FactoryProfile,
    ProductProfile,
    WorkforcePlan,
)
from enterprisesim.mrp.models import MRPOrderLine, MRPRun
from enterprisesim.mrp.service import _summary_for_run
from enterprisesim.procurement.models import ProcurementRun
from enterprisesim.procurement.reports import procurement_snapshot
from enterprisesim.scheduling.config import (
    CapacityOverrides,
    SchedulingConfig,
    load_scheduling_config,
)
from enterprisesim.scheduling.models import SchedulingRun
from enterprisesim.scheduling.reports import compare_schedules
from enterprisesim.scheduling.service import (
    schedule_production,
    schedule_report,
    validate_schedule,
)


def run_scheduling_demonstration(
    session: Session,
    mrp_run_name: str,
    as_of: date,
    horizon: date,
    run_prefix: str,
    *,
    post_receipt_mrp_run_name: str | None = None,
    config: SchedulingConfig | None = None,
) -> dict[str, object]:
    if not run_prefix.strip() or len(run_prefix) > 60:
        raise ValueError("scheduling demonstration prefix must be 1 to 60 characters")
    config = config or load_scheduling_config()
    policy_names = {
        "earliest_due_date": f"{run_prefix}-edd",
        "commercial_priority": f"{run_prefix}-priority",
        "bottleneck_aware": f"{run_prefix}-bottleneck",
        "reduced_machine_capacity": f"{run_prefix}-reduced-capacity",
    }
    for policy, name in list(policy_names.items()):
        overrides = (
            CapacityOverrides(machine_availability_multiplier=Decimal(".80"))
            if policy == "reduced_machine_capacity"
            else CapacityOverrides()
        )
        selected_policy = "earliest_due_date" if policy == "reduced_machine_capacity" else policy
        schedule_production(
            session, name, mrp_run_name, as_of, horizon,
            policy=selected_policy, config=config, overrides=overrides,
        )
    result: dict[str, object] = {
        "matched_mrp_run": mrp_run_name,
        "policy_and_capacity_comparison": compare_schedules(
            session, list(policy_names.values()),
        ),
    }
    if post_receipt_mrp_run_name is not None:
        post_name = f"{run_prefix}-post-receipt"
        result["post_receipt_schedule"] = schedule_production(
            session, post_name, post_receipt_mrp_run_name, as_of, horizon,
            policy="earliest_due_date", config=config,
        )
    return result


def run_scheduling_completion_demonstration(
    session: Session,
    mrp_runs: dict[str, str],
    post_receipt_mrp_run_name: str,
    as_of: date,
    horizon: date,
    run_prefix: str,
    *,
    config: SchedulingConfig | None = None,
) -> dict[str, object]:
    """Run matched inventory, policy, capacity, and dated receipt comparisons."""
    if as_of != date(2026, 3, 31) or horizon != date(2026, 6, 30):
        raise ValueError("the completion demonstration requires 31 March through 30 June 2026")
    if set(mrp_runs) != {"A", "B", "C"}:
        raise ValueError("MRP scenario names must contain exactly A, B, and C")
    if not run_prefix.strip() or len(run_prefix) > 60:
        raise ValueError("scheduling demonstration prefix must be 1 to 60 characters")
    config = config or load_scheduling_config()
    names = {
        "A": f"{run_prefix}-A-edd",
        "B": f"{run_prefix}-B-edd",
        "C": f"{run_prefix}-C-edd",
        "B_priority": f"{run_prefix}-B-priority",
        "B_bottleneck": f"{run_prefix}-B-bottleneck",
        "B_add_machine": f"{run_prefix}-B-add-machine",
        "B_add_labour20": f"{run_prefix}-B-add-labour20",
        "B_machine80": f"{run_prefix}-B-machine80",
        "B_later": f"{run_prefix}-B-later",
    }
    if any(len(name) > 100 for name in names.values()):
        raise ValueError("scheduling demonstration run names exceed 100 characters")
    source_runs = {
        key: session.scalar(select(MRPRun).where(MRPRun.name == name))
        for key, name in mrp_runs.items()
    }
    if any(run is None for run in source_runs.values()):
        missing = [mrp_runs[key] for key, run in source_runs.items() if run is None]
        raise ValueError(f"source MRP scenario run not found: {missing}")
    compatible = {
        (
            run.company_id, run.order_run_id, run.credit_run_id,
            run.manufacturing_revision_id, run.as_of_date, run.horizon_date,
        )
        for run in source_runs.values()
        if run is not None
    }
    if len(compatible) != 1:
        raise ValueError("A/B/C MRP runs are not matched to one demand, credit, and planning population")
    for key, source in source_runs.items():
        if source is None or source.as_of_date != as_of or source.horizon_date < horizon:
            raise ValueError(f"MRP scenario {key} has incompatible as-of or horizon dates")
    later_run = session.scalar(select(MRPRun).where(
        MRPRun.name == post_receipt_mrp_run_name
    ))
    if (
        later_run is None or later_run.company_id != source_runs["B"].company_id
        or later_run.order_run_id != source_runs["B"].order_run_id
        or later_run.credit_run_id != source_runs["B"].credit_run_id
        or later_run.manufacturing_revision_id != source_runs["B"].manufacturing_revision_id
        or later_run.as_of_date != horizon
        or later_run.horizon_date != horizon
    ):
        raise ValueError("post-receipt MRP run must use the B commercial population at the later horizon date")
    session.commit()

    def run_schedule(name: str, mrp_name: str, policy: str,
                     overrides: CapacityOverrides | None = None,
                     schedule_as_of: date = as_of,
                     schedule_horizon: date = horizon) -> dict[str, object]:
        schedule_production(
            session, name, mrp_name, schedule_as_of, schedule_horizon,
            policy=policy, config=config, overrides=overrides or CapacityOverrides(),
        )
        run = session.scalar(select(MRPRun).where(MRPRun.name == mrp_name))
        schedule_run = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == name
        ))
        if run is None or schedule_run is None:
            raise ValueError(f"persisted demonstration schedule is missing: {name}")
        report = schedule_report(session, name)
        validation = validate_schedule(session, schedule_run.id)
        mrp_summary = _summary_for_run(session, run, replay=True)
        order_lines = session.scalars(select(MRPOrderLine).where(
            MRPOrderLine.mrp_run_id == run.id,
            MRPOrderLine.credit_status == "approved",
        )).all()
        finished_by_product: dict[int, Decimal] = {}
        for line in order_lines:
            finished_by_product[line.product_id] = (
                finished_by_product.get(line.product_id, Decimal(0))
                + line.finished_goods_quantity
            )
        sku_by_product = {
            row.product_id: row.sku
            for row in session.scalars(select(ProductProfile))
        }
        missing_skus = sorted(set(finished_by_product) - set(sku_by_product))
        if missing_skus:
            raise ValueError(f"finished-goods coverage products have no SKU profile: {missing_skus}")
        report["finished_goods_coverage_by_sku"] = {
            sku_by_product[key]: str(value)
            for key, value in sorted(finished_by_product.items())
        }
        session.commit()
        return {
            "schedule_run": name,
            "source_mrp_run": mrp_name,
            "source_approved_order_value_gbp": mrp_summary["approved_order_value_gbp"],
            "financial_cost_reconciliation": mrp_summary["financial_cost_reconciliation"],
            "report": report,
            "independent_validation": validation,
        }

    scenario_results = {
        key: run_schedule(names[key], mrp_runs[key], "earliest_due_date")
        for key in ("A", "B", "C")
    }
    schedule_b = scenario_results["B"]["report"]
    bottleneck = schedule_b["bottleneck_assessment"]
    bottleneck_code = bottleneck["work_centre"]
    if not bottleneck_code:
        raise ValueError("B schedule has no identified machine work-centre for capacity sensitivity")

    run_schedule(
        names["B_priority"], mrp_runs["B"], "commercial_priority",
    )
    run_schedule(
        names["B_bottleneck"], mrp_runs["B"], "bottleneck_aware",
    )
    run_schedule(
        names["B_add_machine"], mrp_runs["B"], "earliest_due_date",
        CapacityOverrides(additional_machines={bottleneck_code: 1}),
    )
    weekly_direct_hours: dict[str, Decimal] = {}
    factory_codes = {
        row.facility_id: row.code for row in session.scalars(select(FactoryProfile))
    }
    for workforce, cost_centre in session.execute(
        select(WorkforcePlan, CostCentre).join(CostCentre)
    ):
        if workforce.labour_type == "direct":
            facility_code = factory_codes.get(cost_centre.facility_id)
            if facility_code is not None:
                weekly_direct_hours[facility_code] = weekly_direct_hours.get(
                    facility_code, Decimal(0)
                ) + Decimal(workforce.headcount) * workforce.weekly_hours
    session.commit()
    run_schedule(
        names["B_add_labour20"], mrp_runs["B"], "earliest_due_date",
        CapacityOverrides(
            additional_labour_hours_per_week_by_facility={
                code: hours * Decimal(".20")
                for code, hours in weekly_direct_hours.items()
            }
        ),
    )
    run_schedule(
        names["B_machine80"], mrp_runs["B"], "earliest_due_date",
        CapacityOverrides(machine_availability_multiplier=Decimal(".80")),
    )
    later = run_schedule(
        names["B_later"], post_receipt_mrp_run_name, "earliest_due_date",
        schedule_as_of=horizon, schedule_horizon=horizon,
    )

    procurement_name = None
    if source_runs["B"].procurement_run_id is not None:
        procurement = session.get(ProcurementRun, source_runs["B"].procurement_run_id)
        procurement_name = None if procurement is None else procurement.name
    procurement_report = (
        None if procurement_name is None
        else procurement_snapshot(session, procurement_name, horizon)
    )
    later_summary = _summary_for_run(session, later_run, replay=True)
    session.commit()
    receipt_summary = None
    if procurement_report is not None:
        receipt_quantities: dict[tuple[str, str], dict[str, Decimal]] = {}
        for row in procurement_report["orders"]:
            key = (row["material_code"], row["unit"])
            quantities = receipt_quantities.setdefault(key, {
                "delivered": Decimal(0),
                "accepted": Decimal(0),
                "quarantined": Decimal(0),
                "rejected": Decimal(0),
            })
            for field in quantities:
                quantities[field] += Decimal(row[f"{field}_quantity"])
        receipt_summary = {
            "procurement_run": procurement_report["run"],
            "requisition_count": procurement_report["requisition_count"],
            "purchase_order_line_count": procurement_report["purchase_order_line_count"],
            "receipt_quantities_by_material_unit": [
                {
                    "material_code": material_code,
                    "unit": unit,
                    **{f"{field}_quantity": str(value) for field, value in quantities.items()},
                }
                for (material_code, unit), quantities in sorted(receipt_quantities.items())
            ],
            "inventory_receipt_posting_count": procurement_report["inventory_receipt_posting_count"],
        }
    return {
        "planning_basis": {
            "as_of": as_of.isoformat(), "horizon": horizon.isoformat(),
            "initial_schedules_use_only_mrp_inputs_as_of": as_of.isoformat(),
            "canonical_opening_inventory_used": False,
            "future_realized_supplier_deliveries_in_initial_schedules": False,
            "scheduling_policy_for_A_B_C": "earliest_due_date",
            "resource_overrides_mutate_master_data": False,
        },
        "inventory_scenarios": scenario_results,
        "B_policy_comparison": compare_schedules(
            session, [names["B"], names["B_priority"], names["B_bottleneck"]],
        ),
        "B_capacity_sensitivity": {
            "identified_highest_utilization_work_centre": bottleneck_code,
            "machine_sensitivity_adds_one_machine_without_labour": True,
            "labour_sensitivity_adds_20_percent_direct_weekly_hours_without_machines": {
                key: str(value) for key, value in sorted(weekly_direct_hours.items())
            },
            "runs": compare_schedules(session, [
                names["B"], names["B_add_machine"],
                names["B_add_labour20"], names["B_machine80"],
            ]),
        },
        "procurement_before_after": {
            "initial_mrp_run": mrp_runs["B"],
            "initial_material_shortages_by_unit": _summary_for_run(
                session, source_runs["B"], replay=True
            )["projected_material_shortages_by_unit"],
            "later_mrp_run": post_receipt_mrp_run_name,
            "later_as_of": later_run.as_of_date.isoformat(),
            "later_remaining_shortages_by_unit": later_summary[
                "projected_material_shortages_by_unit"
            ],
            "receipts": receipt_summary,
            "initial_schedule_run": names["B"],
            "later_schedule_run": names["B_later"],
            "initial_scheduled_good_output": schedule_b["scheduled_good_output"],
            "later_scheduled_good_output": later["report"]["scheduled_good_output"],
            "comparability": (
                "Not a matched-horizon comparison: the later MRP is as of 30 June and has a one-day "
                "remaining schedule horizon, while the initial run was as of 31 March. Differences combine "
                "dated inventory receipts, elapsed time, and the shorter remaining horizon. A March-as-of "
                "schedule using June receipts would introduce look-ahead and was not produced."
            ),
        },
        "unsupported_material_validation": (
            scenario_results["B"]["independent_validation"]["unsupported_conditions"]
        ),
        "automatic_policy_selection": False,
    }
