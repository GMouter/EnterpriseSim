"""Finite-capacity production scheduling over immutable MRP snapshots."""

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.order_models import SalesOrder
from enterprisesim.execution.capacity import capacity_commitment_snapshot
from enterprisesim.execution.models import (
    ManufacturingExecutionRun,
    ProductionOrder,
    ProductionOrderEvent,
    ProductionOrderOperation,
)
from enterprisesim.manufacturing.active import Snapshot, digest, master_fingerprint
from enterprisesim.manufacturing.design_comparison import product_operations
from enterprisesim.manufacturing.models import (
    FactoryProfile,
    ProductProfile,
    WorkCentre,
    WorkforcePlan,
    CostCentre,
)
from enterprisesim.manufacturing.activation_models import ManufacturingRevision
from enterprisesim.models import Company, Customer, Facility, Product, ProductDivision
from enterprisesim.mrp.models import (
    MRPCommitmentSnapshot,
    MRPMaterialPlan,
    MRPOrderLine,
    MRPProductionPlan,
    MRPRun,
)
from enterprisesim.scheduling.config import (
    CapacityOverrides,
    SchedulingConfig,
    canonical_config,
    load_scheduling_config,
    policy_fingerprint,
)
from enterprisesim.scheduling.models import (
    ScheduleBatch,
    ScheduleBatchOrderLine,
    ScheduleCapacityPeriod,
    ScheduleOperation,
    ScheduleOperationSegment,
    SchedulingRun,
)

D = Decimal
ZERO = D(0)
POLICIES = {"earliest_due_date", "commercial_priority", "bottleneck_aware"}
PRIORITY = {"critical": 0, "high": 1, "normal": 2, "low": 3}
SIX_PLACES = D("0.000001")


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _six(value: Decimal) -> Decimal:
    return value.quantize(SIX_PLACES, rounding=ROUND_HALF_UP)


def _periods(
    session: Session,
    run: SchedulingRun,
    company: Company,
    config: SchedulingConfig,
    overrides: CapacityOverrides,
    design_snapshot,
    capacity_snapshot: dict[str, object] | None = None,
) -> tuple[dict[tuple[int, datetime], ScheduleCapacityPeriod],
           dict[tuple[int, datetime], ScheduleCapacityPeriod]]:
    factories = {
        row.facility_id: row.code
        for row in session.scalars(select(FactoryProfile))
    }
    facilities = list(session.scalars(
        select(Facility).where(Facility.company_id == company.id).order_by(Facility.id)
    ))
    centres = list(session.scalars(
        select(WorkCentre).where(WorkCentre.facility_id.in_([f.id for f in facilities]))
        .order_by(WorkCentre.code)
    ))
    selected_design = design_snapshot.design_config.designs[design_snapshot.design_name]
    facility_codes = set(factories.values())
    centre_codes = {centre.code for centre in centres}
    unknown_resources = {
        window.resource_code for window in config.downtime_windows
    } - facility_codes - centre_codes
    if unknown_resources:
        raise ValueError(f"downtime config contains unknown resources: {sorted(unknown_resources)}")
    if set(overrides.additional_machines) - centre_codes:
        raise ValueError("machine capacity override references an unknown work centre")
    if set(overrides.additional_labour_hours_per_week_by_facility) - facility_codes:
        raise ValueError("labour capacity override references an unknown facility")
    direct_hours_by_facility: dict[int, Decimal] = defaultdict(Decimal)
    for workforce, cost_centre in session.execute(
        select(WorkforcePlan, CostCentre).join(CostCentre)
    ):
        if workforce.labour_type == "direct" and cost_centre.facility_id in factories:
            direct_hours_by_facility[cost_centre.facility_id] += (
                D(workforce.headcount) * workforce.weekly_hours
            )

    start = datetime.combine(run.as_of_date, time(config.shift_start_hour))
    stop = datetime.combine(run.horizon_date + timedelta(days=1), time(0))
    machine_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod] = {}
    labour_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod] = {}
    windows = config.downtime_windows
    while start < stop:
        if start.weekday() in config.working_weekdays:
            for facility in facilities:
                facility_code = factories.get(facility.id)
                if facility_code is None:
                    raise ValueError(f"facility {facility.id} has no manufacturing profile")
                facility_centres = [centre for centre in centres if centre.facility_id == facility.id]
                facility_shift_hours = max(
                    (centre.shift_hours * centre.shifts_per_day for centre in facility_centres),
                    default=D(8),
                )
                if D(config.shift_start_hour) + facility_shift_hours > D(24):
                    raise ValueError("configured shifts cannot extend past midnight")
                for hour in range(int(facility_shift_hours.to_integral_value(rounding=ROUND_CEILING))):
                    period_start = start + timedelta(hours=hour)
                    facility_end = start + timedelta(hours=float(facility_shift_hours))
                    period_end = min(period_start + timedelta(hours=1), facility_end)
                    duration_hours = D(str(
                        (period_end - period_start).total_seconds()
                    )) / D(3600)
                    downtime_for_facility = [
                        window for window in windows
                        if window.resource_code == facility_code
                        and window.start < period_end and window.end > period_start
                    ]
                    total_direct_weekly = direct_hours_by_facility[facility.id]
                    labour_rate = (
                        total_direct_weekly / (D(len(config.working_weekdays)) * facility_shift_hours)
                        + overrides.additional_labour_hours_per_week_by_facility.get(
                            facility_code, ZERO
                        ) / (D(len(config.working_weekdays)) * facility_shift_hours)
                    )
                    labour_theoretical = _six(labour_rate * duration_hours)
                    labour_downtime = _six(min(
                        labour_theoretical,
                        sum((D(str((min(window.end, period_end) - max(window.start, period_start)).total_seconds()))
                             / D(3600) * labour_rate for window in downtime_for_facility), ZERO),
                    ))
                    labour_scheduled = _six(labour_theoretical - labour_downtime)
                    labour_practical = _six(labour_scheduled * D(str(
                        design_snapshot.design_config.practical_utilisation
                    )))
                    labour_period = ScheduleCapacityPeriod(
                        schedule_run_id=run.id, resource_type="labour",
                        facility_id=facility.id, work_centre_id=None,
                        period_start=period_start, period_end=period_end,
                        theoretical_capacity_hours=labour_theoretical,
                        maintenance_hours=ZERO, downtime_hours=labour_downtime,
                        scheduled_capacity_hours=labour_scheduled,
                        practical_capacity_hours=labour_practical,
                        downtime_reason="; ".join(w.reason for w in downtime_for_facility) or None,
                    )
                    session.add(labour_period)
                    labour_periods[(facility.id, period_start)] = labour_period
                    for centre in facility_centres:
                        centre_end = start + timedelta(
                            hours=float(centre.shift_hours * centre.shifts_per_day)
                        )
                        if period_start >= centre_end:
                            continue
                        centre_period_end = min(period_start + timedelta(hours=1), centre_end)
                        centre_duration = D(str(
                            (centre_period_end - period_start).total_seconds()
                        )) / D(3600)
                        machine_count = selected_design.centres.get(
                            centre.code, centre.machine_count
                        ) + overrides.additional_machines.get(centre.code, 0)
                        theoretical = _six(D(machine_count) * centre_duration)
                        maintenance = _six(theoretical * centre.maintenance_fraction)
                        downtime_windows = [
                            window for window in windows
                            if window.resource_code == centre.code
                            and window.start < centre_period_end and window.end > period_start
                        ]
                        downtime = _six(min(
                            theoretical - maintenance,
                            sum((D(str((min(window.end, centre_period_end) - max(window.start, period_start)).total_seconds()))
                                 / D(3600) * D(machine_count) for window in downtime_windows), ZERO),
                        ))
                        scheduled = _six(max(ZERO, theoretical - maintenance - downtime))
                        practical = _six(
                            scheduled * D(str(design_snapshot.design_config.practical_utilisation))
                            * overrides.machine_availability_multiplier
                        )
                        period = ScheduleCapacityPeriod(
                            schedule_run_id=run.id, resource_type="machine",
                            facility_id=facility.id, work_centre_id=centre.id,
                            period_start=period_start, period_end=centre_period_end,
                            theoretical_capacity_hours=theoretical,
                            maintenance_hours=maintenance, downtime_hours=downtime,
                            scheduled_capacity_hours=scheduled,
                            practical_capacity_hours=practical,
                            downtime_reason="; ".join(w.reason for w in downtime_windows) or None,
                        )
                        session.add(period)
                        machine_periods[(centre.id, period_start)] = period
        start += timedelta(days=1)
    session.flush()
    if capacity_snapshot is not None:
        for committed_period in capacity_snapshot["period_totals"]:
            period_start = datetime.fromisoformat(committed_period["period_start"])
            facility_id = committed_period["facility_id"]
            work_centre_id = committed_period["work_centre_id"]
            machine = machine_periods.get((work_centre_id, period_start))
            labour = labour_periods.get((facility_id, period_start))
            if machine is not None:
                machine.committed_hours = D(committed_period["machine_load_hours"])
            if labour is not None:
                labour.committed_hours = D(committed_period["labour_load_hours"])
    return machine_periods, labour_periods


def _allocate_segment(
    session: Session,
    machine_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod],
    labour_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod],
    facility_id: int,
    work_centre_id: int,
    cursor: datetime,
    machine_load: Decimal,
    labour_load: Decimal,
    segment_type: str,
    operation_id: int,
    sequence_offset: int = 0,
) -> tuple[datetime | None, datetime | None]:
    remaining_machine = machine_load
    remaining_labour = labour_load
    periods = sorted(
        (
            (period_start, machine_period, labour_periods[(facility_id, period_start)])
            for (centre_id, period_start), machine_period in machine_periods.items()
            if centre_id == work_centre_id and period_start >= cursor
        ),
        key=lambda item: item[0],
    )
    first: datetime | None = None
    last: datetime | None = None
    sequence = 0
    allocations: list[tuple[ScheduleCapacityPeriod, ScheduleCapacityPeriod,
                            Decimal, Decimal, datetime]] = []
    for period_start, machine_period, labour_period in periods:
        machine_remaining = (
            machine_period.practical_capacity_hours
            - machine_period.committed_hours
            - machine_period.allocated_hours
        )
        labour_remaining = (
            labour_period.practical_capacity_hours
            - labour_period.committed_hours
            - labour_period.allocated_hours
        )
        if machine_load == 0:
            fraction = min(D(1), labour_remaining / remaining_labour) if remaining_labour else D(1)
        elif labour_load == 0:
            fraction = min(D(1), machine_remaining / remaining_machine) if remaining_machine else D(1)
        else:
            fraction = min(
                machine_remaining / remaining_machine if remaining_machine else D(1),
                labour_remaining / remaining_labour if remaining_labour else D(1),
                D(1),
            )
        if fraction <= 0:
            continue
        used_machine = min(machine_remaining, _six(remaining_machine * fraction))
        used_labour = min(labour_remaining, _six(remaining_labour * fraction))
        if first is None:
            first = period_start
        period_end = machine_period.period_end
        last = period_end
        allocations.append((machine_period, labour_period, used_machine, used_labour, period_start))
        remaining_machine -= used_machine
        remaining_labour -= used_labour
        sequence += 1
        if remaining_machine <= D("0.000001") and remaining_labour <= D("0.000001"):
            for index, (machine_row, labour_row, machine_used, labour_used, slot_start) in enumerate(allocations):
                machine_row.allocated_hours += machine_used
                labour_row.allocated_hours += labour_used
                session.add(ScheduleOperationSegment(
                    operation_id=operation_id,
                    sequence=sequence_offset + index + 1,
                    segment_type=segment_type, start_at=slot_start,
                    end_at=machine_row.period_end,
                    machine_load_hours=machine_used, labour_load_hours=labour_used,
                ))
            return first, last
    return None, None


def _discard_operation_segments(
    session: Session,
    operation_id: int,
    machine_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod],
    labour_periods: dict[tuple[int, datetime], ScheduleCapacityPeriod],
    work_centre_id: int,
    facility_id: int,
) -> None:
    segments = session.scalars(select(ScheduleOperationSegment).where(
        ScheduleOperationSegment.operation_id == operation_id
    )).all()
    for segment in segments:
        slot = segment.start_at.replace(minute=0, second=0, microsecond=0)
        machine = machine_periods.get((work_centre_id, slot))
        labour = labour_periods.get((facility_id, slot))
        if machine is not None:
            machine.allocated_hours -= segment.machine_load_hours
        if labour is not None:
            labour.allocated_hours -= segment.labour_load_hours
        session.delete(segment)


def _material_state(
    session: Session, mrp_run_id: int, need_week: date, as_of: date
) -> tuple[str, date | None, str | None]:
    plans = session.scalars(select(MRPMaterialPlan).where(
        MRPMaterialPlan.mrp_run_id == mrp_run_id,
        MRPMaterialPlan.need_week <= need_week,
    )).all()
    if any(row.projected_shortage > 0 and row.proposed_quantity == 0 for row in plans):
        return "blocked", None, "mrp_material_shortage_without_planned_replenishment"
    if any(row.projected_shortage > 0 or row.proposed_quantity > 0 for row in plans):
        return "conditional", None, \
            "proposed_replenishment_is_not_confirmed_supply"
    return "ready", as_of, None


def _persist_unscheduled_operations(
    session: Session,
    run: SchedulingRun,
    batch: ScheduleBatch,
    operation_facts: list[dict],
    reason: str,
    external_lead_days: int,
) -> None:
    existing = {
        row.sequence: row for row in session.scalars(select(ScheduleOperation).where(
            ScheduleOperation.schedule_batch_id == batch.id
        ))
    }
    predecessor_id = None
    for sequence, fact in enumerate(operation_facts, start=1):
        operation = existing.get(sequence)
        if operation is None:
            route_operation = fact["operation"]
            operation = ScheduleOperation(
                schedule_run_id=run.id, schedule_batch_id=batch.id,
                sequence=sequence,
                operation_code=(
                    route_operation.centre if fact["outsourced"]
                    else fact["centre"].code
                ),
                work_centre_id=None if fact["outsourced"] else fact["centre"].id,
                outsourced=fact["outsourced"],
                setup_hours=fact["setup"], machine_hours=fact["machine"],
                labour_hours=fact["labour"],
                input_quantity=fact["input"], output_quantity=fact["output"],
                yield_fraction=D(str(route_operation.yield_fraction)),
                predecessor_operation_id=predecessor_id,
                external_lead_days=external_lead_days if fact["outsourced"] else 0,
                schedule_status="unscheduled", unscheduled_reason=reason,
            )
            session.add(operation)
            session.flush()
            existing[sequence] = operation
        else:
            operation.schedule_status = "unscheduled"
            operation.unscheduled_reason = reason
            operation.start_at = None
            operation.end_at = None
            operation.predecessor_operation_id = predecessor_id
        predecessor_id = operation.id


def schedule_production(
    session: Session,
    name: str,
    mrp_run_name: str,
    as_of: date,
    horizon: date,
    *,
    policy: str = "earliest_due_date",
    config: SchedulingConfig | None = None,
    overrides: CapacityOverrides | None = None,
    execution_run_name: str | None = None,
) -> dict[str, object]:
    """Persist a planning-only finite-capacity schedule for one MRP branch."""
    config = config or load_scheduling_config()
    overrides = overrides or CapacityOverrides()
    if not name.strip() or len(name) > 100 or policy not in POLICIES:
        raise ValueError("invalid schedule name or policy")
    if horizon < as_of or (horizon - as_of).days > config.maximum_horizon_days:
        raise ValueError("schedule horizon is invalid or exceeds configured maximum")
    config_json = canonical_config(config)
    config_hash = policy_fingerprint(config, policy, overrides)
    with session.begin():
        execution_run = None
        capacity_snapshot = None
        if execution_run_name is not None:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            execution_run = session.scalar(select(ManufacturingExecutionRun).where(
                ManufacturingExecutionRun.name == execution_run_name,
            ).with_for_update())
            if execution_run is None:
                raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        mrp = session.scalar(select(MRPRun).where(MRPRun.name == mrp_run_name))
        if mrp is None:
            raise ValueError(f"MRP run not found: {mrp_run_name}")
        if mrp.status not in {"planned", "released"}:
            raise ValueError("MRP snapshot status cannot be scheduled")
        if as_of != mrp.as_of_date or horizon > mrp.horizon_date:
            raise ValueError("schedule dates must use the MRP as-of date and stay within its horizon")
        if execution_run is not None:
            mrp_snapshot = session.scalar(select(MRPCommitmentSnapshot).where(
                MRPCommitmentSnapshot.mrp_run_id == mrp.id,
            ))
            if (
                as_of < execution_run.as_of_date
                or horizon != execution_run.horizon_date
                or mrp.company_id != execution_run.company_id
                or mrp.order_run_id != execution_run.sales_order_run_id
                or mrp.credit_run_id != execution_run.credit_run_id
                or mrp.inventory_run_id != execution_run.inventory_run_id
                or mrp.manufacturing_revision_id != execution_run.manufacturing_revision_id
                or mrp_snapshot is None
                or mrp_snapshot.execution_run_id != execution_run.id
            ):
                raise ValueError(
                    "revision schedule MRP lineage or dated execution commitment snapshot is incompatible"
                )
            capacity_snapshot = capacity_commitment_snapshot(
                session, execution_run.name, as_of,
            )
        # MRP company_id identifies the legal entity; resolve its paired commercial run below.
        from enterprisesim.commercial.order_models import OrderRun

        order_run = session.get(OrderRun, mrp.order_run_id)
        company_run = session.get(CompanySimulationRun, order_run.company_run_id) if order_run else None
        company = session.get(Company, mrp.company_id)
        if (company_run is None or company is None or order_run is None
                or order_run.company_run_id != company_run.id
                or company_run.company_id != company.id):
            raise ValueError("MRP commercial company simulation run is missing")
        revision = session.get(ManufacturingRevision, mrp.manufacturing_revision_id)
        if (
            revision is None or revision.company_id != company.id
            or digest(revision.payload) != revision.digest
        ):
            raise ValueError("MRP manufacturing revision is invalid")
        if master_fingerprint(session, company.id) != revision.master_digest:
            raise ValueError("manufacturing master data changed since the MRP snapshot")
        design_snapshot = Snapshot.model_validate_json(revision.payload)
        existing = session.scalar(select(SchedulingRun).where(SchedulingRun.name == name))
        input_fact = [
            mrp.id, mrp.input_hash, revision.digest, config_hash, policy, as_of, horizon,
            sorted(overrides.model_dump(mode="json").items()),
            None if execution_run is None else execution_run.id,
            None if capacity_snapshot is None else capacity_snapshot["fingerprint"],
        ]
        input_hash = hashlib.sha256(_json(input_fact).encode("utf-8")).hexdigest()
        if existing is not None:
            if existing.input_hash != input_hash:
                raise ValueError("schedule run name already exists with different inputs")
            return schedule_report(session, name)
        run = SchedulingRun(
            name=name, company_id=company.id, mrp_run_id=mrp.id,
            execution_run_id=None if execution_run is None else execution_run.id,
            company_simulation_run_id=company_run.id, credit_run_id=mrp.credit_run_id,
            inventory_run_id=mrp.inventory_run_id,
            procurement_run_id=mrp.procurement_run_id,
            manufacturing_revision_id=revision.id,
            as_of_date=as_of, horizon_date=horizon, policy=policy,
            config_version=config.version, config_hash=config_hash,
            config_json=_json({"config": json.loads(config_json),
                               "overrides": overrides.model_dump(mode="json")}),
            input_hash=input_hash,
            capacity_snapshot_as_of=(
                None if capacity_snapshot is None else as_of
            ),
            capacity_snapshot_json=(
                None if capacity_snapshot is None else _json(capacity_snapshot)
            ),
            capacity_snapshot_hash=(
                None if capacity_snapshot is None else capacity_snapshot["fingerprint"]
            ),
        )
        session.add(run)
        session.flush()

        plans = session.scalars(select(MRPProductionPlan).where(
            MRPProductionPlan.mrp_run_id == mrp.id
        ).order_by(MRPProductionPlan.need_week, MRPProductionPlan.product_id,
                   MRPProductionPlan.facility_id)).all()
        order_lines = session.scalars(select(MRPOrderLine).where(
            MRPOrderLine.mrp_run_id == mrp.id,
            MRPOrderLine.credit_status == "approved",
            MRPOrderLine.net_production_quantity > 0,
        ).order_by(MRPOrderLine.need_date, MRPOrderLine.order_id,
                   MRPOrderLine.order_line_id)).all()
        source_order_ids = {line.order_id for line in order_lines}
        orders = {
            row.id: row for row in session.scalars(select(SalesOrder).where(
                SalesOrder.id.in_(source_order_ids)
            ))
        } if source_order_ids else {}
        profiles = {
            row.product_id: row for row in session.scalars(select(ProductProfile))
        }
        product_rows = {
            row.id: row for row in session.scalars(select(Product).where(
                Product.id.in_({plan.product_id for plan in plans})
            ))
        } if plans else {}
        divisions = {
            row.id: row for row in session.scalars(select(ProductDivision).where(
                ProductDivision.company_id == company.id
            ))
        }
        allocation_remaining = {line.id: line.net_production_quantity for line in order_lines}
        centre_by_code = {
            row.code: row for row in session.scalars(select(WorkCentre))
        }

        candidate_batches: list[dict] = []
        for plan in plans:
            profile = profiles.get(plan.product_id)
            product = product_rows.get(plan.product_id)
            division = divisions.get(product.division_id) if product is not None else None
            if profile is None or product is None or division is None:
                raise ValueError("MRP production plan references missing product manufacturing data")
            if profile.product_type != "manufactured" or profile.batch_size <= 0:
                raise ValueError("MRP production plan is not a valid manufactured product")
            route = product_operations(
                session, design_snapshot.design_config,
                design_snapshot.design_name, product, profile, division,
            )
            total_yield = D(1)
            for operation in route:
                total_yield *= D(str(operation.yield_fraction))
            remaining_starts = plan.planned_start_quantity
            batch_sequence = 0
            matching_lines = [
                line for line in order_lines
                if line.product_id == plan.product_id
                and line.facility_id == plan.facility_id
                and line.need_date.isocalendar().week == plan.need_week.isocalendar().week
                and line.need_date.isocalendar().year == plan.need_week.isocalendar().year
            ]
            while remaining_starts > 0:
                batch_sequence += 1
                start_quantity = min(D(profile.batch_size), remaining_starts)
                if start_quantity != D(profile.batch_size):
                    raise ValueError(f"MRP batch quantity is not a physical batch multiple for {profile.sku}")
                good_output = start_quantity * total_yield
                needed_output = ZERO
                pegged: list[tuple[MRPOrderLine, Decimal]] = []
                available_output = good_output
                for line in matching_lines:
                    if available_output <= 0:
                        break
                    unpegged = allocation_remaining[line.id]
                    if unpegged <= 0:
                        continue
                    allocation = min(available_output, unpegged)
                    pegged.append((line, allocation))
                    needed_output += allocation
                    available_output -= allocation
                    allocation_remaining[line.id] -= allocation
                delivery = min((line.need_date for line, _ in pegged), default=plan.need_week)
                priority = min(
                    (orders[line.order_id].commercial_priority for line, _ in pegged),
                    key=lambda value: PRIORITY.get(value, 99),
                    default="normal",
                )
                material_status, ready_date, material_reason = _material_state(
                    session, mrp.id, plan.need_week, as_of,
                )
                batch = ScheduleBatch(
                    schedule_run_id=run.id, mrp_production_plan_id=plan.id,
                    batch_sequence=batch_sequence, product_id=plan.product_id,
                    facility_id=plan.facility_id, batch_size=profile.batch_size,
                    planned_start_quantity=start_quantity,
                    required_good_output=needed_output,
                    planned_good_output=good_output,
                    source_order_line_ids_json=_json([line.id for line, _ in pegged]),
                    source_order_references_json=_json([
                        orders[line.order_id].reference for line, _ in pegged
                    ]),
                    requested_delivery_date=delivery,
                    completion_target_date=delivery, commercial_priority=priority,
                    material_status=material_status, material_ready_date=ready_date,
                    schedule_status="unscheduled",
                    unscheduled_reason=material_reason,
                )
                session.add(batch)
                session.flush()
                for line, quantity in pegged:
                    session.add(ScheduleBatchOrderLine(
                        schedule_batch_id=batch.id, order_id=line.order_id,
                        order_line_id=line.order_line_id, allocated_good_quantity=quantity,
                        requested_delivery_date=line.need_date,
                        commercial_priority=orders[line.order_id].commercial_priority,
                    ))
                batch_facts = []
                for index, operation in enumerate(route):
                    centre_code = (
                        f"{next((item.code for item in session.scalars(select(FactoryProfile))
                                 if item.facility_id == plan.facility_id), '')}-{operation.centre}"
                    )
                    work_centre = centre_by_code.get(centre_code)
                    outsourced = operation.centre in design_snapshot.design_config.designs[
                        design_snapshot.design_name
                    ].outsourced_centres
                    if not outsourced and work_centre is None:
                        raise ValueError(f"scheduled work centre is missing: {centre_code}")
                    downstream_yield = D(1)
                    for following in route[index:]:
                        downstream_yield *= D(str(following.yield_fraction))
                    setup_load = ZERO if outsourced else _six(D(str(operation.setup_hours)))
                    machine_load = ZERO if outsourced else _six(
                        D(str(operation.machine_hours)) * good_output / downstream_yield
                    )
                    labour_load = ZERO if outsourced else _six(
                        D(str(operation.labour_hours)) * good_output / downstream_yield
                    )
                    input_quantity = start_quantity
                    for previous in route[:index]:
                        input_quantity *= D(str(previous.yield_fraction))
                    output_quantity = input_quantity * D(str(operation.yield_fraction))
                    batch_facts.append({
                        "operation": operation, "centre": work_centre,
                        "outsourced": outsourced, "machine": machine_load,
                        "labour": labour_load, "setup": setup_load,
                        "input": _six(input_quantity), "output": _six(output_quantity),
                    })
                candidate_batches.append({
                    "batch": batch, "plan": plan, "route": route,
                    "operations": batch_facts, "delivery": delivery,
                    "priority": PRIORITY.get(priority, 99),
                    "bottleneck": max(
                        (
                            (fact["machine"] + fact["setup"]) / D(
                                max(
                                    1,
                                    (design_snapshot.design_config.designs[
                                        design_snapshot.design_name
                                    ].centres.get(
                                        fact["centre"].code, fact["centre"].machine_count
                                    ))
                                    * fact["centre"].shifts_per_day
                                    * int(fact["centre"].shift_hours),
                                )
                            )
                            for fact in batch_facts if fact["centre"] is not None
                        ),
                        default=ZERO,
                    ),
                    "ready_date": ready_date or as_of,
                })
                remaining_starts -= start_quantity

        machine_periods, labour_periods = _periods(
            session, run, company, config, overrides, design_snapshot,
            capacity_snapshot,
        )
        if policy == "earliest_due_date":
            candidate_batches.sort(key=lambda row: (
                row["delivery"], row["priority"], row["batch"].id,
            ))
        elif policy == "commercial_priority":
            candidate_batches.sort(key=lambda row: (
                row["priority"], row["delivery"], row["batch"].id,
            ))
        else:
            candidate_batches.sort(key=lambda row: (
                -row["bottleneck"], row["delivery"], row["priority"], row["batch"].id,
            ))

        for candidate in candidate_batches:
            batch = candidate["batch"]
            if batch.material_status == "blocked":
                batch.unscheduled_reason = "material_shortage_blocks_planning_release"
                _persist_unscheduled_operations(
                    session, run, batch, candidate["operations"],
                    batch.unscheduled_reason, config.external_lead_days,
                )
                continue
            cursor = datetime.combine(
                max(as_of, candidate["ready_date"]),
                time(config.shift_start_hour),
            )
            predecessor_id = None
            failed = False
            for sequence, fact in enumerate(candidate["operations"], start=1):
                operation = fact["operation"]
                if fact["outsourced"]:
                    end = cursor + timedelta(days=config.external_lead_days)
                    if end.date() > horizon:
                        failed = True
                        reason = "external_lead_exceeds_horizon"
                        operation_start = operation_end = None
                    else:
                        operation_start, operation_end = cursor, end
                        session.add(ScheduleOperation(
                            schedule_run_id=run.id, schedule_batch_id=batch.id,
                            sequence=sequence, operation_code=operation.centre,
                            work_centre_id=None, outsourced=True,
                            setup_hours=ZERO, machine_hours=ZERO, labour_hours=ZERO,
                            input_quantity=fact["input"], output_quantity=fact["output"],
                            yield_fraction=D(str(operation.yield_fraction)),
                            predecessor_operation_id=predecessor_id,
                            external_lead_days=config.external_lead_days,
                            schedule_status="scheduled", start_at=operation_start,
                            end_at=operation_end,
                        ))
                        session.flush()
                        predecessor_id = session.scalar(select(ScheduleOperation.id).where(
                            ScheduleOperation.schedule_batch_id == batch.id,
                            ScheduleOperation.sequence == sequence,
                        ))
                        session.add(ScheduleOperationSegment(
                            operation_id=predecessor_id, sequence=1,
                            segment_type="outsourced", start_at=operation_start,
                            end_at=operation_end, machine_load_hours=ZERO,
                            labour_load_hours=ZERO,
                        ))
                        cursor = end
                        continue
                else:
                    operation_row = ScheduleOperation(
                        schedule_run_id=run.id, schedule_batch_id=batch.id,
                        sequence=sequence, operation_code=fact["centre"].code,
                        work_centre_id=fact["centre"].id, outsourced=False,
                        setup_hours=fact["setup"],
                        machine_hours=fact["machine"], labour_hours=fact["labour"],
                        input_quantity=fact["input"], output_quantity=fact["output"],
                        yield_fraction=D(str(operation.yield_fraction)),
                        predecessor_operation_id=predecessor_id,
                        external_lead_days=0, schedule_status="unscheduled",
                    )
                    session.add(operation_row)
                    session.flush()
                    setup_load = fact["setup"]
                    setup_start, setup_end = _allocate_segment(
                        session, machine_periods, labour_periods, batch.facility_id,
                        fact["centre"].id, cursor, setup_load, setup_load,
                        "setup", operation_row.id,
                    ) if setup_load > 0 else (None, cursor)
                    setup_segments = session.scalar(
                        select(ScheduleOperationSegment.sequence)
                        .where(ScheduleOperationSegment.operation_id == operation_row.id)
                        .order_by(ScheduleOperationSegment.sequence.desc()).limit(1)
                    ) or 0
                    processing_start, processing_end = (None, None)
                    if setup_end is not None:
                        processing_start, processing_end = _allocate_segment(
                            session, machine_periods, labour_periods, batch.facility_id,
                            fact["centre"].id, setup_end, fact["machine"], fact["labour"],
                            "processing", operation_row.id, setup_segments,
                        ) if fact["machine"] > 0 or fact["labour"] > 0 else (setup_end, setup_end)
                    if processing_end is None:
                        _discard_operation_segments(
                            session, operation_row.id, machine_periods, labour_periods,
                            fact["centre"].id, batch.facility_id,
                        )
                        failed = True
                        reason = "finite_capacity_exceeded"
                        operation_row.schedule_status = "unscheduled"
                        operation_row.unscheduled_reason = reason
                    else:
                        operation_start = setup_start or processing_start
                        operation_end = processing_end
                        operation_row.schedule_status = "scheduled"
                        operation_row.start_at = operation_start
                        operation_row.end_at = operation_end
                        predecessor_id = operation_row.id
                        cursor = operation_end
                if failed:
                    break
            if failed:
                for operation_row in session.scalars(select(ScheduleOperation).where(
                    ScheduleOperation.schedule_batch_id == batch.id
                )).all():
                    if operation_row.work_centre_id is not None:
                        _discard_operation_segments(
                            session, operation_row.id, machine_periods, labour_periods,
                            operation_row.work_centre_id, batch.facility_id,
                        )
                    else:
                        for segment in session.scalars(select(ScheduleOperationSegment).where(
                            ScheduleOperationSegment.operation_id == operation_row.id
                        )).all():
                            session.delete(segment)
                _persist_unscheduled_operations(
                    session, run, batch, candidate["operations"], reason,
                    config.external_lead_days,
                )
                batch.schedule_status = "unscheduled"
                batch.unscheduled_reason = reason
            else:
                batch.schedule_status = "scheduled"
                scheduled_ops = session.scalars(select(ScheduleOperation).where(
                    ScheduleOperation.schedule_batch_id == batch.id,
                    ScheduleOperation.schedule_status == "scheduled",
                ).order_by(ScheduleOperation.sequence)).all()
                batch.scheduled_start_at = scheduled_ops[0].start_at
                batch.scheduled_completion_at = scheduled_ops[-1].end_at
                batch.unscheduled_reason = None
        session.flush()
        validation = validate_schedule(session, run.id)
        if not validation["valid"]:
            raise ValueError(f"persisted schedule validation failed: {validation['violations']}")
        return schedule_report(session, name)


def validate_schedule(session: Session, schedule_run_id: int) -> dict[str, object]:
    """Validate persisted schedule facts against their frozen planning inputs."""
    violations: list[dict[str, object]] = []

    def report(code: str, record_type: str, record_id: int | str, message: str) -> None:
        violations.append({
            "code": code, "record_type": record_type,
            "record_id": record_id, "message": message,
        })

    run = session.get(SchedulingRun, schedule_run_id)
    if run is None:
        return {
            "schedule_run_id": schedule_run_id, "valid": False,
            "violation_count": 1,
            "violations": [{
                "code": "schedule_run_missing", "record_type": "schedule_run",
                "record_id": schedule_run_id, "message": "schedule run does not exist",
            }],
            "unsupported_conditions": [],
        }
    mrp = session.get(MRPRun, run.mrp_run_id)
    revision = session.get(ManufacturingRevision, run.manufacturing_revision_id)
    snapshot = None
    config = None
    unsupported_conditions: list[str] = [
        "MRP material requirements are aggregated by item, facility, and week; "
        "the source does not persist batch-level material allocations, so "
        "physical material availability and double-allocation cannot be "
        "independently proven per batch."
    ]
    if mrp is None:
        report("source_mrp_missing", "schedule_run", run.id, "source MRP run is missing")
    elif (
        mrp.company_id != run.company_id
        or mrp.manufacturing_revision_id != run.manufacturing_revision_id
        or mrp.as_of_date != run.as_of_date
        or run.horizon_date > mrp.horizon_date
    ):
        report(
            "source_mrp_incompatible", "schedule_run", run.id,
            "source MRP company, revision, or planning dates are incompatible",
        )
    if revision is None:
        report(
            "manufacturing_revision_missing", "schedule_run", run.id,
            "frozen manufacturing revision is missing",
        )
    elif revision.company_id != run.company_id or digest(revision.payload) != revision.digest:
        report(
            "manufacturing_revision_invalid", "schedule_run", run.id,
            "frozen manufacturing revision company or digest is invalid",
        )
    else:
        try:
            snapshot = Snapshot.model_validate_json(revision.payload)
        except ValueError as exc:
            report(
                "manufacturing_snapshot_invalid", "schedule_run", run.id, str(exc),
            )
    try:
        config_data = json.loads(run.config_json)
        config = SchedulingConfig.model_validate(config_data["config"])
        CapacityOverrides.model_validate(config_data["overrides"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        report("schedule_config_invalid", "schedule_run", run.id, str(exc))

    capacity = session.scalars(select(ScheduleCapacityPeriod).where(
        ScheduleCapacityPeriod.schedule_run_id == schedule_run_id
    )).all()
    carried_machine: dict[tuple[int, datetime], Decimal] = defaultdict(Decimal)
    carried_labour: dict[tuple[int, datetime], Decimal] = defaultdict(Decimal)
    if run.execution_run_id is not None:
        if (
            run.capacity_snapshot_as_of is None
            or run.capacity_snapshot_as_of != run.as_of_date
            or run.capacity_snapshot_json is None
            or run.capacity_snapshot_hash is None
        ):
            report(
                "missing_carried_forward_commitments", "schedule_run", run.id,
                "revision-aware schedule is missing its dated capacity snapshot",
            )
        else:
            try:
                saved_capacity = json.loads(run.capacity_snapshot_json)
                fingerprint_body = {
                    key: value for key, value in saved_capacity.items()
                    if key != "fingerprint"
                }
                saved_fingerprint = hashlib.sha256(
                    _json(fingerprint_body).encode("utf-8")
                ).hexdigest()
                if (
                    saved_fingerprint != saved_capacity.get("fingerprint")
                    or saved_fingerprint != run.capacity_snapshot_hash
                    or saved_capacity.get("execution_run_id") != run.execution_run_id
                    or saved_capacity.get("inventory_run_id") != run.inventory_run_id
                    or saved_capacity.get("effective_date") != run.capacity_snapshot_as_of.isoformat()
                ):
                    report(
                        "stale_capacity_snapshot", "schedule_run", run.id,
                        "capacity snapshot fingerprint, execution lineage, or effective date is invalid",
                    )

                persisted_keys: dict[tuple[object, ...], dict[str, object]] = {}
                for row in saved_capacity.get("commitments", []):
                    key = (
                        row.get("production_order_id"),
                        row.get("production_order_operation_id"),
                        row.get("segment_sequence"),
                        row.get("start_at"),
                        row.get("end_at"),
                        row.get("machine_load_hours"),
                        row.get("labour_load_hours"),
                    )
                    if key in persisted_keys:
                        report(
                            "duplicate_capacity_allocations", "capacity_snapshot",
                            str(key), "capacity snapshot repeats a released operation segment",
                        )
                    persisted_keys[key] = row

                execution_orders = session.scalars(select(ProductionOrder).where(
                    ProductionOrder.execution_run_id == run.execution_run_id,
                    ProductionOrder.created_date <= run.capacity_snapshot_as_of,
                ).order_by(ProductionOrder.id)).all()
                order_ids = [order.id for order in execution_orders]
                events_by_order: dict[int, list[ProductionOrderEvent]] = defaultdict(list)
                if order_ids:
                    for event in session.scalars(select(ProductionOrderEvent).where(
                        ProductionOrderEvent.production_order_id.in_(order_ids),
                        ProductionOrderEvent.event_date <= run.capacity_snapshot_as_of,
                    ).order_by(
                        ProductionOrderEvent.event_date,
                        ProductionOrderEvent.sequence,
                        ProductionOrderEvent.id,
                    )):
                        events_by_order[event.production_order_id].append(event)

                reconstructed_keys: dict[tuple[object, ...], bool] = {}
                reconstructed_periods: dict[
                    tuple[int, int, datetime], dict[str, Decimal]
                ] = defaultdict(lambda: {"machine": ZERO, "labour": ZERO})
                for order in execution_orders:
                    order_events = events_by_order.get(order.id, [])
                    if not any(event.status == "released" for event in order_events):
                        continue
                    if order_events[-1].status not in {"released", "cancelled"}:
                        continue
                    cancelled_events = [
                        event for event in order_events if event.status == "cancelled"
                    ]
                    cancelled_at = cancelled_events[-1].event_date if cancelled_events else None
                    source_batch = session.get(ScheduleBatch, order.schedule_batch_id)
                    if source_batch is None:
                        report(
                            "missing_carried_forward_commitments", "production_order",
                            order.reference, "released order source schedule batch is missing",
                        )
                        continue
                    scheduled_operations = session.scalars(select(ScheduleOperation).where(
                        ScheduleOperation.schedule_batch_id == source_batch.id,
                    ).order_by(ScheduleOperation.sequence)).all()
                    production_operations = session.scalars(
                        select(ProductionOrderOperation).where(
                            ProductionOrderOperation.production_order_id == order.id,
                        ).order_by(ProductionOrderOperation.sequence)
                    ).all()
                    scheduled_by_sequence = {
                        operation.sequence: operation for operation in scheduled_operations
                    }
                    for production_operation in production_operations:
                        scheduled_operation = scheduled_by_sequence.get(
                            production_operation.sequence
                        )
                        if scheduled_operation is None or (
                            scheduled_operation.operation_code != production_operation.operation_code
                            or scheduled_operation.work_centre_id != production_operation.work_centre_id
                            or scheduled_operation.setup_hours != production_operation.setup_hours
                            or scheduled_operation.machine_hours != production_operation.machine_hours
                            or scheduled_operation.labour_hours != production_operation.labour_hours
                            or scheduled_operation.start_at != production_operation.planned_start_at
                            or scheduled_operation.end_at != production_operation.planned_completion_at
                        ):
                            report(
                                "missing_carried_forward_commitments", "production_order_operation",
                                production_operation.id,
                                "released operation no longer matches its frozen source schedule",
                            )
                            continue
                        if production_operation.outsourced:
                            continue
                        centre = session.get(WorkCentre, production_operation.work_centre_id)
                        if centre is None or centre.facility_id != order.facility_id:
                            report(
                                "invalid_resource_identity", "production_order_operation",
                                production_operation.id,
                                "released operation references a missing or cross-facility work centre",
                            )
                            continue
                        segments = session.scalars(select(ScheduleOperationSegment).where(
                            ScheduleOperationSegment.operation_id == scheduled_operation.id,
                        ).order_by(ScheduleOperationSegment.sequence)).all()
                        for segment in segments:
                            if cancelled_at is not None and segment.start_at.date() >= cancelled_at:
                                continue
                            elapsed = segment.end_at.date() < run.capacity_snapshot_as_of
                            key = (
                                order.id,
                                production_operation.id,
                                segment.sequence,
                                segment.start_at.isoformat(),
                                segment.end_at.isoformat(),
                                str(segment.machine_load_hours),
                                str(segment.labour_load_hours),
                            )
                            reconstructed_keys[key] = elapsed
                            slot = segment.start_at.replace(minute=0, second=0, microsecond=0)
                            period_key = (order.facility_id, centre.id, slot)
                            reconstructed_periods[period_key]["machine"] += segment.machine_load_hours
                            reconstructed_periods[period_key]["labour"] += segment.labour_load_hours
                            if slot >= datetime.combine(run.as_of_date, time.min):
                                carried_machine[(centre.id, slot)] += segment.machine_load_hours
                                carried_labour[(order.facility_id, slot)] += segment.labour_load_hours

                missing_keys = set(reconstructed_keys) - set(persisted_keys)
                extra_keys = set(persisted_keys) - set(reconstructed_keys)
                if missing_keys:
                    report(
                        "missing_carried_forward_commitments", "schedule_run", run.id,
                        f"capacity snapshot omits {len(missing_keys)} released operation segments",
                    )
                if extra_keys:
                    report(
                        "incorrect_cancelled_commitment_treatment", "schedule_run", run.id,
                        f"capacity snapshot retains {len(extra_keys)} inactive or invalid segments",
                    )
                for key in set(reconstructed_keys) & set(persisted_keys):
                    saved_row = persisted_keys[key]
                    expected_elapsed = reconstructed_keys[key]
                    if saved_row.get("unresolved_elapsed_commitment") is not expected_elapsed:
                        report(
                            "incorrect_elapsed_commitment_treatment", "capacity_snapshot",
                            str(key), "elapsed released operation is not identified as unresolved",
                        )

                saved_periods = {
                    (
                        row.get("facility_id"),
                        row.get("work_centre_id"),
                        row.get("period_start"),
                    ): row for row in saved_capacity.get("period_totals", [])
                }
                expected_period_keys = {
                    (facility_id, work_centre_id, slot.isoformat())
                    for facility_id, work_centre_id, slot in reconstructed_periods
                }
                if set(saved_periods) != expected_period_keys:
                    report(
                        "stale_capacity_snapshot", "schedule_run", run.id,
                        "capacity snapshot contains missing or extraneous period totals",
                    )
                for (facility_id, work_centre_id, slot), values in reconstructed_periods.items():
                    saved_row = saved_periods.get((
                        facility_id, work_centre_id, slot.isoformat(),
                    ))
                    if saved_row is None or (
                        D(saved_row.get("machine_load_hours", "0")) != values["machine"]
                        or D(saved_row.get("labour_load_hours", "0")) != values["labour"]
                    ):
                        report(
                            "stale_capacity_snapshot", "capacity_snapshot",
                            slot.isoformat(), "persisted capacity period totals differ from released operations",
                        )
            except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                report(
                    "stale_capacity_snapshot", "schedule_run", run.id,
                    f"capacity snapshot cannot be independently reconstructed: {exc}",
                )

    machine_capacity = {
        (row.work_centre_id, row.period_start): row for row in capacity
        if row.resource_type == "machine"
    }
    labour_capacity = {
        (row.facility_id, row.period_start): row for row in capacity
        if row.resource_type == "labour"
    }
    for (work_centre_id, period_start), machine_load in carried_machine.items():
        if machine_load > 0 and (work_centre_id, period_start) not in machine_capacity:
            report(
                "carried_commitment_calendar_missing", "capacity_period",
                f"{work_centre_id}:{period_start.isoformat()}",
                "carried machine commitment has no matching capacity calendar slot",
            )
    for (facility_id, period_start), labour_load in carried_labour.items():
        if labour_load > 0 and (facility_id, period_start) not in labour_capacity:
            report(
                "carried_commitment_calendar_missing", "capacity_period",
                f"{facility_id}:{period_start.isoformat()}",
                "carried labour commitment has no matching capacity calendar slot",
            )
    operations = session.scalars(select(ScheduleOperation).where(
        ScheduleOperation.schedule_run_id == schedule_run_id
    ).order_by(ScheduleOperation.schedule_batch_id, ScheduleOperation.sequence)).all()
    by_id = {row.id: row for row in operations}
    batches = session.scalars(select(ScheduleBatch).where(
        ScheduleBatch.schedule_run_id == schedule_run_id
    ).order_by(ScheduleBatch.id)).all()
    batches_by_plan: dict[int, list[ScheduleBatch]] = defaultdict(list)
    batches_by_id = {row.id: row for row in batches}
    for batch in batches:
        batches_by_plan[batch.mrp_production_plan_id].append(batch)
    operations_by_batch: dict[int, list[ScheduleOperation]] = defaultdict(list)
    for operation in operations:
        operations_by_batch[operation.schedule_batch_id].append(operation)
        if operation.schedule_batch_id not in batches_by_id:
            report(
                "operation_batch_missing", "operation", operation.id,
                "operation references a batch outside this schedule",
            )

    plans = []
    source_lines: dict[int, MRPOrderLine] = {}
    source_lines_by_order_line: dict[int, MRPOrderLine] = {}
    if mrp is not None:
        plans = session.scalars(select(MRPProductionPlan).where(
            MRPProductionPlan.mrp_run_id == mrp.id
        )).all()
        source_lines = {
            row.id: row for row in session.scalars(select(MRPOrderLine).where(
                MRPOrderLine.mrp_run_id == mrp.id,
                MRPOrderLine.credit_status == "approved",
                MRPOrderLine.net_production_quantity > 0,
            ))
        }
        source_lines_by_order_line = {
            row.order_line_id: row for row in source_lines.values()
        }
    plan_by_id = {row.id: row for row in plans}
    profiles = {
        row.product_id: row for row in session.scalars(select(ProductProfile))
    }
    products = {
        row.id: row for row in session.scalars(select(Product))
    }
    divisions = {
        row.id: row for row in session.scalars(select(ProductDivision).where(
            ProductDivision.company_id == run.company_id
        ))
    }
    factory_codes = {
        row.facility_id: row.code for row in session.scalars(select(FactoryProfile))
    }
    route_by_product: dict[int, list] = {}
    yield_by_product: dict[int, Decimal] = {}
    if snapshot is not None:
        for plan in plans:
            product = products.get(plan.product_id)
            profile = profiles.get(plan.product_id)
            division = divisions.get(product.division_id) if product is not None else None
            if product is None or profile is None or division is None:
                report(
                    "mrp_product_reference_missing", "mrp_production_plan", plan.id,
                    "MRP plan product, profile, or division is missing",
                )
                continue
            try:
                route = product_operations(
                    session, snapshot.design_config, snapshot.design_name,
                    product, profile, division,
                )
            except ValueError as exc:
                report("source_route_invalid", "mrp_production_plan", plan.id, str(exc))
                continue
            route_by_product[plan.product_id] = route
            total_yield = D(1)
            for route_operation in route:
                total_yield *= D(str(route_operation.yield_fraction))
            yield_by_product[plan.product_id] = total_yield
            related_batches = batches_by_plan.get(plan.id, [])
            starts = sum((row.planned_start_quantity for row in related_batches), ZERO)
            output = sum((row.planned_good_output for row in related_batches), ZERO)
            if starts != plan.planned_start_quantity:
                report(
                    "batch_start_quantity_mismatch", "mrp_production_plan", plan.id,
                    f"planned starts {starts} do not equal source MRP {plan.planned_start_quantity}",
                )
            if abs(output - plan.planned_output_quantity) > D("0.00001"):
                report(
                    "batch_output_quantity_mismatch", "mrp_production_plan", plan.id,
                    f"batch good output {output} does not equal source MRP {plan.planned_output_quantity}",
                )
        for batch in batches:
            plan = plan_by_id.get(batch.mrp_production_plan_id)
            if plan is None:
                report(
                    "batch_source_plan_missing", "batch", batch.id,
                    "batch does not reference a production plan in the source MRP run",
                )
                continue
            if batch.product_id != plan.product_id or batch.facility_id != plan.facility_id:
                report(
                    "batch_source_identity_mismatch", "batch", batch.id,
                    "batch product or facility differs from its MRP production plan",
                )
            route = route_by_product.get(batch.product_id)
            route_yield = yield_by_product.get(batch.product_id)
            if route is None or route_yield is None:
                continue
            expected_output = batch.planned_start_quantity * route_yield
            if abs(expected_output - batch.planned_good_output) > D("0.00001"):
                report(
                    "batch_yield_mismatch", "batch", batch.id,
                    f"stored good output {batch.planned_good_output} differs from route yield output {expected_output}",
                )
            if batch.batch_size <= 0 or (
                batch.planned_start_quantity > batch.batch_size
                or batch.planned_start_quantity <= 0
            ):
                report(
                    "physical_batch_size_invalid", "batch", batch.id,
                    "planned start quantity is not a valid single physical batch",
                )
            if batch.batch_sequence <= 0:
                report("batch_sequence_invalid", "batch", batch.id, "batch sequence must be positive")

            links = session.scalars(select(ScheduleBatchOrderLine).where(
                ScheduleBatchOrderLine.schedule_batch_id == batch.id
            )).all()
            linked_quantity = sum((row.allocated_good_quantity for row in links), ZERO)
            if linked_quantity != batch.required_good_output:
                report(
                    "batch_pegging_mismatch", "batch", batch.id,
                    f"pegged quantity {linked_quantity} does not equal required output {batch.required_good_output}",
                )
            try:
                persisted_ids = json.loads(batch.source_order_line_ids_json)
                linked_ids = sorted(
                    source_lines_by_order_line[row.order_line_id].id
                    for row in links if row.order_line_id in source_lines_by_order_line
                )
                if sorted(persisted_ids) != linked_ids:
                    report(
                        "batch_pegging_identifiers_mismatch", "batch", batch.id,
                        "persisted source order-line identifiers do not match pegging rows",
                    )
            except (TypeError, json.JSONDecodeError):
                report(
                    "batch_pegging_json_invalid", "batch", batch.id,
                    "source order-line identifiers are not valid JSON",
                )
            for link in links:
                source_line = source_lines_by_order_line.get(link.order_line_id)
                if (
                    source_line is None or source_line.order_id != link.order_id
                    or source_line.product_id != batch.product_id
                    or source_line.facility_id != batch.facility_id
                ):
                    report(
                        "pegging_source_line_invalid", "batch_order_link", link.id,
                        "pegging does not reference an eligible compatible MRP order line",
                    )

            expected_route = route
            batch_operations = operations_by_batch.get(batch.id, [])
            if len(batch_operations) != len(expected_route):
                report(
                    "routing_operation_count_mismatch", "batch", batch.id,
                    f"persisted operation count {len(batch_operations)} differs from route count {len(expected_route)}",
                )
            design = snapshot.design_config.designs[snapshot.design_name]
            input_quantity = batch.planned_start_quantity
            for sequence, route_operation in enumerate(expected_route, start=1):
                matches = [op for op in batch_operations if op.sequence == sequence]
                if len(matches) != 1:
                    report(
                        "routing_operation_missing_or_duplicate", "batch", batch.id,
                        f"expected exactly one persisted operation at route sequence {sequence}",
                    )
                    input_quantity *= D(str(route_operation.yield_fraction))
                    continue
                operation = matches[0]
                outsourced = route_operation.centre in design.outsourced_centres
                centre_code = (
                    f"{factory_codes.get(batch.facility_id, '')}-{route_operation.centre}"
                )
                expected_centre = session.scalar(select(WorkCentre.id).where(
                    WorkCentre.code == centre_code
                ))
                if (
                    operation.operation_code != (
                        route_operation.centre if outsourced else centre_code
                    )
                    or operation.outsourced != outsourced
                    or operation.work_centre_id != (None if outsourced else expected_centre)
                ):
                    report(
                        "routing_operation_reference_mismatch", "operation", operation.id,
                        "operation does not match the frozen routing work centre or outsourcing status",
                    )
                expected_output = input_quantity * D(str(route_operation.yield_fraction))
                if (
                    abs(operation.input_quantity - input_quantity) > D("0.00001")
                    or abs(operation.output_quantity - expected_output) > D("0.00001")
                    or abs(operation.yield_fraction - D(str(route_operation.yield_fraction))) > D("0.00000001")
                ):
                    report(
                        "operation_quantity_mismatch", "operation", operation.id,
                        "operation input, output, or yield does not reconcile to the batch route",
                    )
                downstream_yield = D(1)
                for later in expected_route[sequence - 1:]:
                    downstream_yield *= D(str(later.yield_fraction))
                expected_setup = ZERO if outsourced else _six(D(str(route_operation.setup_hours)))
                expected_machine = ZERO if outsourced else _six(
                    D(str(route_operation.machine_hours))
                    * batch.planned_good_output / downstream_yield
                )
                expected_labour = ZERO if outsourced else _six(
                    D(str(route_operation.labour_hours))
                    * batch.planned_good_output / downstream_yield
                )
                if (
                    abs(operation.setup_hours - expected_setup) > D("0.00001")
                    or abs(operation.machine_hours - expected_machine) > D("0.00001")
                    or abs(operation.labour_hours - expected_labour) > D("0.00001")
                ):
                    report(
                        "operation_workload_mismatch", "operation", operation.id,
                        "persisted setup or processing workload differs from the frozen route",
                    )
                expected_predecessor = (
                    next((item.id for item in batch_operations if item.sequence == sequence - 1), None)
                )
                if operation.predecessor_operation_id != expected_predecessor:
                    report(
                        "operation_precedence_reference_invalid", "operation", operation.id,
                        "operation predecessor does not match the immediately preceding route operation",
                    )
                input_quantity = expected_output

            relevant_materials = []
            if mrp is not None:
                relevant_materials = session.scalars(select(MRPMaterialPlan).where(
                    MRPMaterialPlan.mrp_run_id == mrp.id,
                    MRPMaterialPlan.need_week <= plan.need_week,
                )).all()
            expected_status = (
                "blocked" if any(
                    row.projected_shortage > 0 and row.proposed_quantity == 0
                    for row in relevant_materials
                ) else "conditional" if any(
                    row.projected_shortage > 0 or row.proposed_quantity > 0
                    for row in relevant_materials
                ) else "ready"
            )
            if batch.material_status != expected_status:
                report(
                    "material_readiness_mismatch", "batch", batch.id,
                    f"stored material status {batch.material_status} differs from dated MRP status {expected_status}",
                )
            if expected_status == "blocked" and batch.schedule_status == "scheduled":
                report(
                    "material_blocked_batch_scheduled", "batch", batch.id,
                    "a material-blocked batch must not have a scheduled route",
                )
            if expected_status == "blocked" and any(
                row.schedule_status == "scheduled"
                for row in operations_by_batch.get(batch.id, [])
            ):
                report(
                    "material_blocked_operation_scheduled", "batch", batch.id,
                    "material-blocked batch contains a scheduled operation",
                )
            if expected_status == "ready" and batch.material_ready_date is None:
                report(
                    "material_ready_date_missing", "batch", batch.id,
                    "ready batch has no dated material-ready assertion",
                )

    allocated_by_order_line: dict[int, Decimal] = defaultdict(Decimal)
    for link in session.scalars(select(ScheduleBatchOrderLine).join(
        ScheduleBatch, ScheduleBatch.id == ScheduleBatchOrderLine.schedule_batch_id
    ).where(ScheduleBatch.schedule_run_id == schedule_run_id)):
        allocated_by_order_line[link.order_line_id] += link.allocated_good_quantity
    for line_id, quantity in allocated_by_order_line.items():
        line = source_lines_by_order_line.get(line_id)
        if line is None or quantity > line.net_production_quantity:
            report(
                "order_line_overallocated", "mrp_order_line", line_id,
                f"schedule pegging quantity {quantity} exceeds eligible MRP production demand",
            )
    for line_id, line in source_lines_by_order_line.items():
        if allocated_by_order_line.get(line_id, ZERO) != line.net_production_quantity:
            report(
                "order_line_underallocated", "mrp_order_line", line_id,
                f"schedule pegging quantity {allocated_by_order_line.get(line_id, ZERO)} "
                f"does not reconcile to MRP production quantity {line.net_production_quantity}",
            )

    machine_usage: dict[tuple[int, datetime], Decimal] = defaultdict(Decimal)
    labour_usage: dict[tuple[int, datetime], Decimal] = defaultdict(Decimal)
    config_start = time(config.shift_start_hour) if config is not None else None
    configured_downtime = config.downtime_windows if config is not None else []
    for operation in operations:
        if operation.schedule_status == "scheduled":
            if operation.start_at is None or operation.end_at is None:
                report("scheduled_operation_time_missing", "operation", operation.id,
                       "scheduled operation is missing timestamps")
            elif operation.end_at <= operation.start_at:
                report("operation_duration_invalid", "operation", operation.id,
                       "operation end must follow its start")
            elif operation.start_at.date() < run.as_of_date:
                report("operation_before_as_of", "operation", operation.id,
                       "operation starts before the schedule as-of date")
            elif operation.end_at > datetime.combine(run.horizon_date + timedelta(days=1), time.min):
                report("operation_after_horizon", "operation", operation.id,
                       "operation ends beyond the schedule horizon")
            if operation.predecessor_operation_id is not None:
                predecessor = by_id.get(operation.predecessor_operation_id)
                if predecessor is None or predecessor.schedule_status != "scheduled":
                    report("operation_predecessor_missing", "operation", operation.id,
                           "scheduled operation has an invalid predecessor")
                elif (
                    operation.start_at is not None and predecessor.end_at is not None
                    and predecessor.end_at > operation.start_at
                ):
                    report("operation_precedence_violated", "operation", operation.id,
                           "predecessor ends after this operation starts")
        segments = session.scalars(select(ScheduleOperationSegment).where(
            ScheduleOperationSegment.operation_id == operation.id
        ).order_by(ScheduleOperationSegment.sequence)).all()
        if operation.schedule_status == "scheduled" and not segments:
            report("scheduled_operation_segments_missing", "operation", operation.id,
                   "scheduled operation has no persisted schedule segments")
        if operation.schedule_status == "unscheduled" and (
            operation.start_at is not None or operation.end_at is not None
        ):
            report("unscheduled_operation_has_time", "operation", operation.id,
                   "unscheduled operation must not have start or end timestamps")
        previous_end = None
        batch = batches_by_id.get(operation.schedule_batch_id)
        for segment in segments:
            if segment.end_at <= segment.start_at:
                report("segment_duration_invalid", "segment", segment.id,
                       "segment end must follow its start")
            if segment.start_at.date() < run.as_of_date:
                report("segment_before_as_of", "segment", segment.id,
                       "segment starts before the schedule as-of date")
            if segment.end_at > datetime.combine(run.horizon_date + timedelta(days=1), time.min):
                report("segment_after_horizon", "segment", segment.id,
                       "segment ends beyond the schedule horizon")
            if operation.schedule_status == "unscheduled":
                report("unscheduled_operation_has_segment", "segment", segment.id,
                       "unscheduled operation must not retain capacity segments")
            if previous_end is not None and segment.start_at < previous_end:
                report("operation_segments_overlap", "segment", segment.id,
                       "operation segments overlap or are out of sequence")
            previous_end = segment.end_at
            slot = segment.start_at.replace(minute=0, second=0, microsecond=0)
            if operation.outsourced:
                if segment.segment_type != "outsourced":
                    report("outsourced_segment_type_invalid", "segment", segment.id,
                           "outsourced operation must use outsourced segments")
                if segment.machine_load_hours != 0 or segment.labour_load_hours != 0:
                    report("outsourced_internal_capacity_used", "segment", segment.id,
                           "outsourced operation consumes internal capacity")
                if (
                    operation.external_lead_days < 0
                    or segment.end_at - segment.start_at != timedelta(days=operation.external_lead_days)
                ):
                    report("outsourced_lead_time_mismatch", "segment", segment.id,
                           "outsourced segment duration differs from configured synthetic lead time")
            elif operation.work_centre_id is not None and batch is not None:
                machine = machine_capacity.get((operation.work_centre_id, slot))
                labour = labour_capacity.get((batch.facility_id, slot))
                if machine is None:
                    report("machine_calendar_period_missing", "segment", segment.id,
                           "internal operation segment has no matching machine calendar period")
                if labour is None:
                    report("labour_calendar_period_missing", "segment", segment.id,
                           "internal operation segment has no matching labour calendar period")
                if machine is not None and (
                    segment.start_at < machine.period_start or segment.end_at > machine.period_end
                ):
                    report("segment_outside_machine_period", "segment", segment.id,
                           "internal segment falls outside its machine capacity period")
                if machine is not None and (
                    machine.period_start.minute != 0
                    or segment.start_at.minute != 0
                    or segment.end_at != machine.period_end
                ):
                    report("segment_granularity_invalid", "segment", segment.id,
                           "internal segment does not match the configured hourly capacity period")
                if config_start is not None and (
                    segment.start_at.time() < config_start
                    or segment.start_at.weekday() not in config.working_weekdays
                ):
                    report("segment_outside_working_calendar", "segment", segment.id,
                           "internal segment is outside configured shift start or working weekdays")
                centre = session.get(WorkCentre, operation.work_centre_id)
                resource_codes = {
                    code for code in (
                        None if centre is None else centre.code,
                        factory_codes.get(batch.facility_id),
                    ) if code is not None
                }
                for window in configured_downtime:
                    if (
                        window.resource_code in resource_codes
                        and segment.start_at < window.end
                        and window.start < segment.end_at
                    ):
                        report("segment_during_resource_downtime", "segment", segment.id,
                               f"segment overlaps downtime window for {window.resource_code}")
                machine_usage[(operation.work_centre_id, slot)] += segment.machine_load_hours
                labour_usage[(batch.facility_id, slot)] += segment.labour_load_hours
            elif not operation.outsourced and (
                segment.machine_load_hours != 0 or segment.labour_load_hours != 0
            ):
                report("operation_without_work_centre_load", "segment", segment.id,
                       "operation without an internal work centre has internal resource load")
        if operation.schedule_status == "scheduled" and operation.outsourced:
            if operation.work_centre_id is not None or operation.setup_hours != 0 \
                    or operation.machine_hours != 0 or operation.labour_hours != 0:
                report("outsourced_workload_invalid", "operation", operation.id,
                       "outsourced operations must not identify an internal centre or internal hours")
            if len(segments) != 1 or any(row.segment_type != "outsourced" for row in segments):
                report("outsourced_segments_invalid", "operation", operation.id,
                       "scheduled outsourced operation requires exactly one outsourced segment")
        if operation.schedule_status == "scheduled" and not operation.outsourced:
            total_machine = sum((row.machine_load_hours for row in segments), ZERO)
            total_labour = sum((row.labour_load_hours for row in segments), ZERO)
            if (
                total_machine > operation.setup_hours + operation.machine_hours + D("0.00001")
                or total_labour > operation.setup_hours + operation.labour_hours + D("0.00001")
            ):
                report(
                    "duplicate_operation_allocation", "operation", operation.id,
                    "persisted segment load duplicates or exceeds the operation workload",
                )
            setup_machine = sum((row.machine_load_hours for row in segments
                                 if row.segment_type == "setup"), ZERO)
            setup_labour = sum((row.labour_load_hours for row in segments
                                if row.segment_type == "setup"), ZERO)
            process_machine = sum((row.machine_load_hours for row in segments
                                   if row.segment_type == "processing"), ZERO)
            process_labour = sum((row.labour_load_hours for row in segments
                                  if row.segment_type == "processing"), ZERO)
            if abs(setup_machine - operation.setup_hours) > D("0.00001") \
                    or abs(setup_labour - operation.setup_hours) > D("0.00001"):
                report("setup_duration_mismatch", "operation", operation.id,
                       "setup segment hours do not reconcile to setup workload")
            if abs(process_machine - operation.machine_hours) > D("0.00001") \
                    or abs(process_labour - operation.labour_hours) > D("0.00001"):
                report("processing_duration_mismatch", "operation", operation.id,
                       "processing segment hours do not reconcile to processing workload")
    for period in capacity:
        key = (period.work_centre_id, period.period_start) if period.resource_type == "machine" \
            else (period.facility_id, period.period_start)
        used = machine_usage.get(key, ZERO) if period.resource_type == "machine" \
            else labour_usage.get(key, ZERO)
        expected_committed = carried_machine.get(key, ZERO) if period.resource_type == "machine" \
            else carried_labour.get(key, ZERO)
        if abs(period.committed_hours - expected_committed) > D("0.00001"):
            report(
                "stale_capacity_snapshot", "capacity_period", period.id,
                f"stored carried commitment {period.committed_hours} differs from independent reconstruction "
                f"{expected_committed}",
            )
        if abs(period.allocated_hours - used) > D("0.00001"):
            report("capacity_segment_reconciliation_mismatch", "capacity_period", period.id,
                   f"stored allocation {period.allocated_hours} differs from segment loads {used}")
        occupied = used + expected_committed
        if occupied > period.practical_capacity_hours:
            if period.resource_type == "machine":
                report(
                    "machine_overlap", "capacity_period", period.id,
                    f"carried plus new machine load {occupied} exceeds practical capacity "
                    f"{period.practical_capacity_hours}",
                )
            else:
                report(
                    "labour_overallocation", "capacity_period", period.id,
                    f"carried plus new labour load {occupied} exceeds practical capacity "
                    f"{period.practical_capacity_hours}",
                )
            report("resource_capacity_exceeded", "capacity_period", period.id,
                   f"combined segment load {occupied} exceeds practical capacity "
                   f"{period.practical_capacity_hours}")
    for operation in operations:
        predecessor = by_id.get(operation.predecessor_operation_id)
        if predecessor is not None and predecessor.schedule_batch_id != operation.schedule_batch_id:
            report("predecessor_batch_mismatch", "operation", operation.id,
                   "operation predecessor belongs to a different batch")
    scheduled_count = sum(row.schedule_status == "scheduled" for row in operations)
    unscheduled_count = sum(row.schedule_status == "unscheduled" for row in operations)
    return {
        "schedule_run_id": schedule_run_id,
        "valid": not violations,
        "scheduled_operation_count": scheduled_count,
        "unscheduled_operation_count": unscheduled_count,
        "capacity_period_count": len(capacity),
        "violation_count": len(violations),
        "violations": violations,
        "unsupported_conditions": unsupported_conditions,
    }


def schedule_report(session: Session, name: str) -> dict[str, object]:
    run = session.scalar(select(SchedulingRun).where(SchedulingRun.name == name))
    if run is None:
        raise ValueError(f"schedule run not found: {name}")
    batches = session.scalars(select(ScheduleBatch).where(
        ScheduleBatch.schedule_run_id == run.id
    ).order_by(ScheduleBatch.requested_delivery_date, ScheduleBatch.id)).all()
    operations = session.scalars(select(ScheduleOperation).where(
        ScheduleOperation.schedule_run_id == run.id
    ).order_by(ScheduleOperation.schedule_batch_id, ScheduleOperation.sequence)).all()
    segments = session.scalars(select(ScheduleOperationSegment).join(
        ScheduleOperation, ScheduleOperation.id == ScheduleOperationSegment.operation_id
    ).where(ScheduleOperation.schedule_run_id == run.id)).all()
    capacities = session.scalars(select(ScheduleCapacityPeriod).where(
        ScheduleCapacityPeriod.schedule_run_id == run.id
    )).all()
    facility_names = {
        row.id: row.name for row in session.scalars(select(Facility))
    }
    work_centres = {
        row.id: row.code for row in session.scalars(select(WorkCentre))
    }
    product_skus = {
        row.product_id: row.sku for row in session.scalars(select(ProductProfile))
    }
    order_lines = session.scalars(select(ScheduleBatchOrderLine).join(
        ScheduleBatch, ScheduleBatch.id == ScheduleBatchOrderLine.schedule_batch_id
    ).where(ScheduleBatch.schedule_run_id == run.id)).all()
    order_ids = {row.order_id for row in order_lines}
    orders = {
        row.id: row for row in session.scalars(select(SalesOrder).where(
            SalesOrder.id.in_(order_ids)
        ))
    } if order_ids else {}
    customer_ids = {row.customer_id for row in orders.values()}
    customers = {
        row.id: row.name for row in session.scalars(select(Customer).where(
            Customer.id.in_(customer_ids)
        ))
    } if customer_ids else {}
    batch_by_id = {row.id: row for row in batches}
    operation_by_id = {row.id: row for row in operations}
    segment_workload: dict[tuple[str, int, str, int], dict[str, Decimal]] = {}
    for segment in segments:
        operation = operation_by_id.get(segment.operation_id)
        batch = batch_by_id.get(operation.schedule_batch_id) if operation is not None else None
        if (
            operation is None or batch is None or operation.outsourced
            or operation.work_centre_id is None or segment.segment_type == "outsourced"
        ):
            continue
        month = segment.start_at.strftime("%Y-%m")
        for resource_type, dimension_id, load in (
            ("machine", operation.work_centre_id, segment.machine_load_hours),
            ("labour", batch.facility_id, segment.labour_load_hours),
        ):
            key = (resource_type, dimension_id, month, batch.facility_id)
            totals = segment_workload.setdefault(key, {"setup": ZERO, "processing": ZERO})
            if segment.segment_type == "setup":
                totals["setup"] += load
            elif segment.segment_type == "processing":
                totals["processing"] += load
    operations_by_batch: dict[int, list[ScheduleOperation]] = defaultdict(list)
    for operation in operations:
        operations_by_batch[operation.schedule_batch_id].append(operation)
    capacity_rollups: dict[tuple[str, int, str, int | None], dict[str, Decimal]] = {}
    for period in capacities:
        month = period.period_start.strftime("%Y-%m")
        dimension_id = (
            period.work_centre_id if period.resource_type == "machine"
            else period.facility_id
        )
        key = (period.resource_type, dimension_id, month, period.facility_id)
        totals = capacity_rollups.setdefault(key, {
            "theoretical": ZERO, "maintenance": ZERO, "downtime": ZERO,
            "scheduled": ZERO, "practical": ZERO, "allocated": ZERO,
            "committed": ZERO,
        })
        totals["theoretical"] += period.theoretical_capacity_hours
        totals["maintenance"] += period.maintenance_hours
        totals["downtime"] += period.downtime_hours
        totals["scheduled"] += period.scheduled_capacity_hours
        totals["practical"] += period.practical_capacity_hours
        totals["allocated"] += period.allocated_hours
        totals["committed"] += period.committed_hours
    for key, workload in segment_workload.items():
        totals = capacity_rollups.get(key)
        if totals is not None:
            totals["setup"] = workload["setup"]
            totals["processing"] = workload["processing"]

    def capacity_row(key, totals: dict[str, Decimal]) -> dict[str, object]:
        resource_type, dimension_id, month, facility_id = key
        denominator = totals["practical"]
        return {
            "resource_type": resource_type,
            "facility_id": facility_id if resource_type == "machine" else dimension_id,
            "facility": facility_names.get(facility_id if resource_type == "machine" else dimension_id),
            "work_centre_id": dimension_id if resource_type == "machine" else None,
            "work_centre": work_centres.get(dimension_id) if resource_type == "machine" else None,
            "period": month,
            "theoretical_hours": str(totals["theoretical"]),
            "maintenance_hours": str(totals["maintenance"]),
            "downtime_hours": str(totals["downtime"]),
            "scheduled_capacity_hours": str(totals["scheduled"]),
            "practical_available_hours": str(denominator),
            "gross_practical_capacity_hours": str(denominator),
            "carried_forward_committed_hours": str(totals["committed"]),
            "newly_scheduled_hours": str(totals["allocated"]),
            "scheduled_hours": str(totals["allocated"]),
            "scheduled_setup_hours": str(totals.get("setup", ZERO)),
            "scheduled_processing_hours": str(totals.get("processing", ZERO)),
            "remaining_hours": str(denominator - totals["committed"] - totals["allocated"]),
            "utilization_percent": str(
                ZERO if denominator == 0 else _six(
                    (totals["committed"] + totals["allocated"]) / denominator * D(100)
                )
            ),
        }
    capacity_by_resource_period = [
        capacity_row(key, values)
        for key, values in sorted(capacity_rollups.items())
    ]
    facility_rollups: dict[tuple[str, int, str], dict[str, Decimal]] = {}
    for period in capacities:
        key = (period.resource_type, period.facility_id, period.period_start.strftime("%Y-%m"))
        totals = facility_rollups.setdefault(key, {
            "theoretical": ZERO, "maintenance": ZERO, "downtime": ZERO,
            "scheduled": ZERO, "practical": ZERO, "allocated": ZERO,
            "committed": ZERO,
        })
        totals["theoretical"] += period.theoretical_capacity_hours
        totals["maintenance"] += period.maintenance_hours
        totals["downtime"] += period.downtime_hours
        totals["scheduled"] += period.scheduled_capacity_hours
        totals["practical"] += period.practical_capacity_hours
        totals["allocated"] += period.allocated_hours
        totals["committed"] += period.committed_hours
    for (resource_type, dimension_id, month, _), workload in segment_workload.items():
        totals = facility_rollups.get((resource_type, dimension_id, month))
        if totals is not None:
            totals["setup"] = totals.get("setup", ZERO) + workload["setup"]
            totals["processing"] = totals.get("processing", ZERO) + workload["processing"]
    facility_capacity = [{
        "resource_type": key[0], "facility_id": key[1],
        "facility": facility_names.get(key[1]), "period": key[2],
        "theoretical_hours": str(values["theoretical"]),
        "maintenance_hours": str(values["maintenance"]),
        "downtime_hours": str(values["downtime"]),
        "scheduled_capacity_hours": str(values["scheduled"]),
        "practical_available_hours": str(values["practical"]),
        "gross_practical_capacity_hours": str(values["practical"]),
        "carried_forward_committed_hours": str(values["committed"]),
        "newly_scheduled_hours": str(values["allocated"]),
        "scheduled_hours": str(values["allocated"]),
        "scheduled_setup_hours": str(values.get("setup", ZERO)),
        "scheduled_processing_hours": str(values.get("processing", ZERO)),
        "remaining_hours": str(
            values["practical"] - values["committed"] - values["allocated"]
        ),
        "utilization_percent": str(
            ZERO if values["practical"] == 0
            else _six(
                (values["committed"] + values["allocated"])
                / values["practical"] * D(100)
            )
        ),
    } for key, values in sorted(facility_rollups.items())]
    work_centre_capacity = [
        row for row in capacity_by_resource_period if row["resource_type"] == "machine"
    ]
    capacity_by_month: dict[tuple[str, str], dict[str, Decimal]] = {}
    for row in capacities:
        key = (row.resource_type, row.period_start.strftime("%Y-%m"))
        totals = capacity_by_month.setdefault(key, {
            "theoretical": ZERO, "maintenance": ZERO, "downtime": ZERO,
            "scheduled": ZERO, "practical": ZERO, "allocated": ZERO,
            "committed": ZERO,
        })
        totals["theoretical"] += row.theoretical_capacity_hours
        totals["maintenance"] += row.maintenance_hours
        totals["downtime"] += row.downtime_hours
        totals["scheduled"] += row.scheduled_capacity_hours
        totals["practical"] += row.practical_capacity_hours
        totals["allocated"] += row.allocated_hours
        totals["committed"] += row.committed_hours
    for (resource_type, _, month, _), workload in segment_workload.items():
        totals = capacity_by_month.get((resource_type, month))
        if totals is not None:
            totals["setup"] = totals.get("setup", ZERO) + workload["setup"]
            totals["processing"] = totals.get("processing", ZERO) + workload["processing"]
    month_rows = [{
        "resource_type": key[0], "period": key[1],
        "theoretical_hours": str(values["theoretical"]),
        "maintenance_hours": str(values["maintenance"]),
        "downtime_hours": str(values["downtime"]),
        "scheduled_capacity_hours": str(values["scheduled"]),
        "practical_available_hours": str(values["practical"]),
        "gross_practical_capacity_hours": str(values["practical"]),
        "carried_forward_committed_hours": str(values["committed"]),
        "newly_scheduled_hours": str(values["allocated"]),
        "scheduled_hours": str(values["allocated"]),
        "scheduled_setup_hours": str(values.get("setup", ZERO)),
        "scheduled_processing_hours": str(values.get("processing", ZERO)),
        "remaining_hours": str(
            values["practical"] - values["committed"] - values["allocated"]
        ),
        "utilization_percent": str(
            ZERO if values["practical"] == 0
            else _six(
                (values["committed"] + values["allocated"])
                / values["practical"] * D(100)
            )
        ),
    } for key, values in sorted(capacity_by_month.items())]

    scheduled = [batch for batch in batches if batch.schedule_status == "scheduled"]
    unscheduled = [batch for batch in batches if batch.schedule_status == "unscheduled"]
    sku_totals: dict[int, dict[str, object]] = {}
    material_totals: dict[str, dict[str, Decimal]] = {}
    outsourced_by_sku: dict[int, dict[str, object]] = {}
    for batch in batches:
        totals = sku_totals.setdefault(batch.product_id, {
            "batch_count": 0, "required": ZERO, "planned": ZERO, "planned_start": ZERO,
            "scheduled_planned": ZERO, "unscheduled_planned": ZERO,
            "scheduled_required": ZERO, "unscheduled_required": ZERO,
            "material_ready_batch_count": 0, "conditional_batch_count": 0,
            "blocked_batch_count": 0, "first_completion": None,
            "last_completion": None, "late_required": ZERO,
            "unresolved_required": ZERO,
        })
        totals["batch_count"] += 1
        totals["required"] += batch.required_good_output
        totals["planned"] += batch.planned_good_output
        totals["planned_start"] += batch.planned_start_quantity
        totals[f"{batch.schedule_status}_planned"] += batch.planned_good_output
        totals[f"{batch.schedule_status}_required"] += batch.required_good_output
        material_count_key = {
            "ready": "material_ready_batch_count",
            "conditional": "conditional_batch_count",
            "blocked": "blocked_batch_count",
        }[batch.material_status]
        totals[material_count_key] += 1
        if batch.schedule_status == "scheduled" and batch.scheduled_completion_at is not None:
            previous = totals["last_completion"]
            completion_date = batch.scheduled_completion_at.date()
            totals["first_completion"] = (
                completion_date if totals["first_completion"] is None
                else min(totals["first_completion"], completion_date)
            )
            totals["last_completion"] = (
                completion_date if previous is None else max(previous, completion_date)
            )
            if completion_date > batch.completion_target_date:
                totals["late_required"] += batch.required_good_output
        elif batch.schedule_status == "unscheduled":
            totals["unresolved_required"] += batch.required_good_output
        material = material_totals.setdefault(batch.material_status, {
            "batch_count": ZERO, "planned_start_quantity": ZERO,
            "planned_good_output": ZERO, "scheduled_good_output": ZERO,
            "unscheduled_good_output": ZERO,
        })
        material["batch_count"] += 1
        material["planned_start_quantity"] += batch.planned_start_quantity
        material["planned_good_output"] += batch.planned_good_output
        material[f"{batch.schedule_status}_good_output"] += batch.planned_good_output
        for operation in operations_by_batch.get(batch.id, []):
            if operation.outsourced:
                external = outsourced_by_sku.setdefault(batch.product_id, {
                    "operation_count": 0, "planned_processing_quantity": ZERO,
                    "minimum_lead_days": None, "maximum_lead_days": None,
                })
                external["operation_count"] += 1
                external["planned_processing_quantity"] += operation.input_quantity
                external["minimum_lead_days"] = (
                    operation.external_lead_days
                    if external["minimum_lead_days"] is None
                    else min(external["minimum_lead_days"], operation.external_lead_days)
                )
                external["maximum_lead_days"] = (
                    operation.external_lead_days
                    if external["maximum_lead_days"] is None
                    else max(external["maximum_lead_days"], operation.external_lead_days)
                )
    sku_report = [{
        "product_id": product_id, "sku": product_skus.get(product_id),
        "batch_count": values["batch_count"],
        "required_good_quantity": str(values["required"]),
        "planned_start_quantity": str(values["planned_start"]),
        "planned_good_quantity": str(values["planned"]),
        "fully_scheduled_batch_count": sum(
            batch.product_id == product_id and batch.schedule_status == "scheduled"
            for batch in batches
        ),
        "unscheduled_batch_count": sum(
            batch.product_id == product_id and batch.schedule_status == "unscheduled"
            for batch in batches
        ),
        "scheduled_planned_good_quantity": str(values["scheduled_planned"]),
        "unscheduled_planned_good_quantity": str(values["unscheduled_planned"]),
        "scheduled_required_good_quantity": str(values["scheduled_required"]),
        "unscheduled_required_good_quantity": str(values["unscheduled_required"]),
        "material_ready_batch_count": values["material_ready_batch_count"],
        "conditional_batch_count": values["conditional_batch_count"],
        "material_blocked_batch_count": values["blocked_batch_count"],
        "late_required_good_quantity": str(values["late_required"]),
        "unresolved_required_good_quantity": str(values["unresolved_required"]),
        "first_planned_completion_date": (
            None if values["first_completion"] is None else values["first_completion"].isoformat()
        ),
        "last_planned_completion_date": (
            None if values["last_completion"] is None else values["last_completion"].isoformat()
        ),
    } for product_id, values in sorted(sku_totals.items())]
    order_totals: dict[int, dict[str, object]] = {}
    for link in order_lines:
        batch = batch_by_id[link.schedule_batch_id]
        order = orders.get(link.order_id)
        completion = batch.scheduled_completion_at.date() if batch.scheduled_completion_at else None
        unresolved = batch.schedule_status != "scheduled"
        days_late = max(0, (completion - link.requested_delivery_date).days) if completion else None
        key = link.order_id
        details = order_totals.setdefault(key, {
            "order_id": key, "order_reference": order.reference if order else None,
            "customer_id": order.customer_id if order else None,
            "customer": customers.get(order.customer_id) if order else None,
            "required_good_quantity": ZERO, "scheduled_quantity": ZERO,
            "late_quantity": ZERO, "unresolved_quantity": ZERO,
            "late_requirement_count": 0, "unresolved_requirement_count": 0,
            "lateness_days_quantity": ZERO, "maximum_known_lateness_days": 0,
            "latest_planned_completion_date": None,
        })
        details["required_good_quantity"] += link.allocated_good_quantity
        if unresolved:
            details["unresolved_quantity"] += link.allocated_good_quantity
            details["unresolved_requirement_count"] += 1
        else:
            details["scheduled_quantity"] += link.allocated_good_quantity
            if days_late and days_late > 0:
                details["late_quantity"] += link.allocated_good_quantity
                details["late_requirement_count"] += 1
                details["lateness_days_quantity"] += (
                    D(days_late) * link.allocated_good_quantity
                )
                details["maximum_known_lateness_days"] = max(
                    details["maximum_known_lateness_days"], days_late
                )
            if completion is not None:
                current = details["latest_planned_completion_date"]
                details["latest_planned_completion_date"] = (
                    completion if current is None else max(current, completion)
                )
    customer_order_report = [{
        **details,
        "required_good_quantity": str(details["required_good_quantity"]),
        "scheduled_quantity": str(details["scheduled_quantity"]),
        "late_quantity": str(details["late_quantity"]),
        "unresolved_quantity": str(details["unresolved_quantity"]),
        "late_requirement_count": details["late_requirement_count"],
        "unresolved_requirement_count": details["unresolved_requirement_count"],
        "maximum_known_lateness_days": details["maximum_known_lateness_days"],
        "latest_planned_completion_date": (
            None if details["latest_planned_completion_date"] is None
            else details["latest_planned_completion_date"].isoformat()
        ),
    } for _, details in sorted(order_totals.items())]
    required_order_quantity = sum(
        (row["required_good_quantity"] for row in order_totals.values()), ZERO
    )
    late_order_quantity = sum(
        (row["late_quantity"] for row in order_totals.values()), ZERO
    )
    unresolved_order_quantity = sum(
        (row["unresolved_quantity"] for row in order_totals.values()), ZERO
    )
    scheduled_order_quantity = required_order_quantity - unresolved_order_quantity
    weighted_lateness = sum(
        (row["lateness_days_quantity"] for row in order_totals.values()), ZERO
    )
    late_requirement_count = sum(
        int(row["late_requirement_count"]) for row in order_totals.values()
    )
    unresolved_requirement_count = sum(
        int(row["unresolved_requirement_count"]) for row in order_totals.values()
    )
    maximum_known_lateness_days = max(
        (int(row["maximum_known_lateness_days"]) for row in order_totals.values()),
        default=0,
    )
    machine_by_centre: dict[int, dict[str, Decimal]] = {}
    for period in capacities:
        if period.resource_type != "machine" or period.work_centre_id is None:
            continue
        totals = machine_by_centre.setdefault(period.work_centre_id, {
            "practical": ZERO, "allocated": ZERO, "committed": ZERO,
        })
        totals["practical"] += period.practical_capacity_hours
        totals["allocated"] += period.allocated_hours
        totals["committed"] += period.committed_hours
    bottleneck = max(
        machine_by_centre.items(),
        key=lambda item: (
            ZERO if item[1]["practical"] == 0
            else (item[1]["allocated"] + item[1]["committed"]) / item[1]["practical"]
        ),
        default=None,
    )
    return {
        "run": run.name, "mrp_run_id": run.mrp_run_id,
        "as_of": run.as_of_date.isoformat(), "horizon": run.horizon_date.isoformat(),
        "policy": run.policy, "input_hash": run.input_hash,
        "batch_count": len(batches), "scheduled_batch_count": len(scheduled),
        "unscheduled_batch_count": len(unscheduled),
        "partial_batch_count": 0,
        "fully_scheduled_batch_count": len(scheduled),
        "material_status_counts": {
            status: sum(batch.material_status == status for batch in batches)
            for status in ("ready", "conditional", "blocked")
        },
        "required_good_output": str(sum(
            (batch.required_good_output for batch in batches), ZERO
        )),
        "planned_good_output": str(sum(
            (batch.planned_good_output for batch in batches), ZERO
        )),
        "scheduled_planned_good_output": str(sum(
            (batch.planned_good_output for batch in scheduled), ZERO
        )),
        "unscheduled_planned_good_output": str(sum(
            (batch.planned_good_output for batch in unscheduled), ZERO
        )),
        "scheduled_good_output": str(sum(
            (batch.required_good_output for batch in scheduled), ZERO
        )),
        "unscheduled_good_output": str(sum(
            (batch.required_good_output for batch in unscheduled), ZERO
        )),
        "capacity_utilisation": {
            resource: {
                "allocated_hours": str(allocated := sum(
                    (row.allocated_hours for row in capacities if row.resource_type == resource), ZERO
                )),
                "carried_forward_committed_hours": str(committed := sum(
                    (row.committed_hours for row in capacities if row.resource_type == resource), ZERO
                )),
                "occupied_hours": str(allocated + committed),
                "practical_capacity_hours": str(capacity := sum(
                    (row.practical_capacity_hours for row in capacities if row.resource_type == resource), ZERO
                )),
                "utilization_percent": str(
                    ZERO if capacity == 0 else _six((allocated + committed) / capacity * D(100))
                ),
            } for resource in ("machine", "labour")
        },
        "capacity_snapshot": {
            "execution_run_id": run.execution_run_id,
            "as_of": (
                None if run.capacity_snapshot_as_of is None
                else run.capacity_snapshot_as_of.isoformat()
            ),
            "fingerprint": run.capacity_snapshot_hash,
            "unresolved_elapsed_commitments": (
                [] if run.capacity_snapshot_json is None
                else json.loads(run.capacity_snapshot_json).get(
                    "unresolved_elapsed_commitments", [],
                )
            ),
        },
        "capacity_by_facility_month": facility_capacity,
        "capacity_by_work_centre_month": work_centre_capacity,
        "capacity_by_period": month_rows,
        "bottleneck_assessment": {
            "criterion": "highest allocated hours divided by practical available hours over the horizon",
            "work_centre_id": None if bottleneck is None else bottleneck[0],
            "work_centre": None if bottleneck is None else work_centres.get(bottleneck[0]),
            "utilization_percent": (
                None if bottleneck is None or bottleneck[1]["practical"] == 0
                else str(_six(
                    bottleneck[1]["allocated"] / bottleneck[1]["practical"] * D(100)
                ))
            ),
            "interpretation": (
                "Highest utilization identifies a planning bottleneck candidate; it does not by itself "
                "prove a constraint on achievable output."
            ),
        },
        "production_by_sku": sku_report,
        "material_status_workload": {
            status: {
                "batch_count": int(values["batch_count"]),
                "planned_start_quantity": str(values["planned_start_quantity"]),
                "planned_good_output": str(values["planned_good_output"]),
                "scheduled_good_output": str(values["scheduled_good_output"]),
                "unscheduled_good_output": str(values["unscheduled_good_output"]),
            }
            for status, values in sorted(material_totals.items())
        },
        "customer_order_delivery": customer_order_report,
        "service_performance": {
            "required_good_quantity": str(required_order_quantity),
            "scheduled_requirement_quantity": str(scheduled_order_quantity),
            "on_time_scheduled_requirement_quantity": str(scheduled_order_quantity - late_order_quantity),
            "late_scheduled_requirement_quantity": str(late_order_quantity),
            "unresolved_unscheduled_requirement_quantity": str(unresolved_order_quantity),
            "expected_late_or_unresolved_requirement_count": (
                late_requirement_count + unresolved_requirement_count
            ),
            "average_known_lateness_days_per_scheduled_quantity": str(
                ZERO if scheduled_order_quantity == 0
                else _six(weighted_lateness / scheduled_order_quantity)
            ),
            "average_lateness_days_on_late_scheduled_quantity": str(
                ZERO if late_order_quantity == 0
                else _six(weighted_lateness / late_order_quantity)
            ),
            "maximum_known_scheduled_lateness_days": maximum_known_lateness_days,
            "requirements_in_denominator": True,
            "unscheduled_demand_excluded": False,
            "late_scheduled_batch_count": sum(
                batch.scheduled_completion_at is not None
                and batch.scheduled_completion_at.date() > batch.completion_target_date
                for batch in scheduled
            ),
            "unresolved_batch_count": len(unscheduled),
            "lateness_note": (
                "Unscheduled quantities remain in the requirement denominator and are reported as unresolved; "
                "they are not assigned a fabricated completion date or lateness duration."
            ),
        },
        "outsourced_workload_by_sku": [{
            "product_id": product_id, "sku": product_skus.get(product_id),
            "operation_count": values["operation_count"],
            "planned_processing_quantity": str(values["planned_processing_quantity"]),
            "minimum_synthetic_lead_days": values["minimum_lead_days"],
            "maximum_synthetic_lead_days": values["maximum_lead_days"],
        } for product_id, values in sorted(outsourced_by_sku.items())],
        "batches": [{
            "id": batch.id, "product_id": batch.product_id,
            "facility_id": batch.facility_id, "sequence": batch.batch_sequence,
            "starts": str(batch.planned_start_quantity),
            "required_good_output": str(batch.required_good_output),
            "planned_good_output": str(batch.planned_good_output),
            "material_status": batch.material_status,
            "material_ready_date": None if batch.material_ready_date is None
                else batch.material_ready_date.isoformat(),
            "schedule_status": batch.schedule_status,
            "reason": batch.unscheduled_reason,
            "start": None if batch.scheduled_start_at is None else batch.scheduled_start_at.isoformat(),
            "completion": None if batch.scheduled_completion_at is None
                else batch.scheduled_completion_at.isoformat(),
            "order_line_ids": json.loads(batch.source_order_line_ids_json),
        } for batch in batches],
        "operations": [{
            "batch_id": operation.schedule_batch_id, "sequence": operation.sequence,
            "code": operation.operation_code, "work_centre_id": operation.work_centre_id,
            "outsourced": operation.outsourced, "status": operation.schedule_status,
            "start": None if operation.start_at is None else operation.start_at.isoformat(),
            "end": None if operation.end_at is None else operation.end_at.isoformat(),
            "machine_hours": str(operation.machine_hours),
            "setup_hours": str(operation.setup_hours),
            "labour_hours": str(operation.labour_hours),
        } for operation in operations],
        "late_scheduled_batch_count": sum(
            batch.scheduled_completion_at is not None
            and batch.scheduled_completion_at.date() > batch.completion_target_date
            for batch in scheduled
        ),
    }
