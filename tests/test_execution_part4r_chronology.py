from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit_models import CreditDecision
from enterprisesim.commercial.order_models import SalesOrder, SalesOrderLine
from enterprisesim.execution.capabilities import revised_release_capability
from enterprisesim.execution.capacity import capacity_commitment_snapshot
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.execution.models import (
    ExecutionPlanRevision,
    ManufacturingExecutionRun,
    ProductionMaterialRequirement,
    ProductionMaterialReservation,
    ProductionOrder,
    ProductionOrderOperation,
    ProductionOrderPegging,
)
from enterprisesim.execution.service import (
    ExecutionConfig,
    _allocate_requirements,
    _commitment_excess,
    _commercial_blockers,
    _released_commitments,
    create_execution_plan_revision,
    create_execution_run,
    generate_production_orders,
    release_production_orders,
    validate_production_execution,
)
from enterprisesim.inventory.models import (
    InventoryItem,
    InventoryLocation,
    InventoryWarehouse,
)
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.inventory.service import (
    receive_inventory,
)
from enterprisesim.manufacturing.models import (
    BomLine,
    BomVersion,
    FactoryProfile,
    Material,
    ProductProfile,
    WorkCentre,
)
from enterprisesim.mrp.models import MRPProductionPlan, MRPMaterialPlan, MRPRun
from enterprisesim.mrp.service import plan_mrp, release_mrp_requisitions
from enterprisesim.procurement.config import load_procurement_config
from enterprisesim.procurement.models import (
    GoodsReceipt,
    ProcurementRun,
    PurchaseOrderLine,
    PurchaseRequisition,
)
from enterprisesim.procurement.service import (
    create_procurement_run,
    generate_purchase_orders,
    process_goods_receipts,
    seed_supplier_commercial_profiles,
    select_suppliers,
    simulate_deliveries,
)
from enterprisesim.scheduling.config import DowntimeWindow, load_scheduling_config
from enterprisesim.scheduling.models import (
    ScheduleCapacityPeriod,
    SchedulingRun,
)
from enterprisesim.scheduling.service import schedule_production, validate_schedule
from test_mrp import mrp_ready, mrp_reference


COMPANY = "Meridian Industrial Systems Ltd"
SCENARIO = "part4r-chronology"
PROBE_MRP = f"{SCENARIO}-mrp-probe"
INITIAL_MRP = f"{SCENARIO}-mrp-1"
INITIAL_SCHEDULE = f"{SCENARIO}-schedule-1"
EXECUTION_RUN = f"{SCENARIO}-execution"
PROCUREMENT_RUN = f"{SCENARIO}-procurement"
INVENTORY_RUN = "mrp-empty-stock"
INITIAL_AS_OF = date(2026, 3, 31)
RECEIPT_AS_OF = date(2026, 5, 15)
REVISION_EFFECTIVE = date(2026, 5, 16)
HORIZON = date(2026, 6, 30)


def _seed_initial_batch_material(session, probe_mrp_name):
    production = session.scalar(select(MRPProductionPlan).join(
        MRPRun, MRPRun.id == MRPProductionPlan.mrp_run_id,
    ).where(
        MRPRun.name == probe_mrp_name,
    ).order_by(
        MRPProductionPlan.need_week, MRPProductionPlan.product_id,
    ).limit(1))
    assert production is not None
    profile = session.scalar(select(ProductProfile).where(
        ProductProfile.product_id == production.product_id,
    ))
    bom = session.scalar(select(BomVersion).where(
        BomVersion.product_id == production.product_id,
        BomVersion.effective_from <= INITIAL_AS_OF,
        (BomVersion.effective_to.is_(None)
         | (BomVersion.effective_to >= INITIAL_AS_OF)),
    ).order_by(BomVersion.effective_from.desc(), BomVersion.id.desc()).limit(1))
    assert profile is not None and bom is not None
    lines = session.execute(select(BomLine, Material).join(
        Material, Material.id == BomLine.material_id,
    ).where(BomLine.bom_id == bom.id).order_by(BomLine.id)).all()
    assert lines
    stock_receipts = []
    for line, material in lines:
        category = (
            "raw_materials"
            if material.category in {"Steel", "Aluminium", "Castings"}
            else "purchased_components"
        )
        item = session.scalar(select(InventoryItem).where(
            InventoryItem.material_id == material.id,
            InventoryItem.category == category,
        ))
        assert item is not None
        location = session.scalar(select(InventoryLocation).join(
            InventoryWarehouse,
            InventoryWarehouse.id == InventoryLocation.warehouse_id,
        ).where(
            InventoryWarehouse.facility_id == production.facility_id,
            InventoryLocation.location_type == (
                "material_storage" if category == "raw_materials"
                else "component_storage"
            ),
        ).order_by(InventoryWarehouse.code, InventoryLocation.code).limit(1))
        assert location is not None
        quantity = (
            Decimal(profile.batch_size) * line.quantity
            / (Decimal(1) - line.scrap_rate)
        )
        quantum = Decimal(1).scaleb(-item.quantity_scale)
        quantity = (
            quantity / quantum
        ).to_integral_value(rounding=ROUND_CEILING) * quantum
        stock_receipts.append((
            item.item_code, production.facility_id, location.code, quantity,
        ))
    return stock_receipts, production.product_id


def _fundable_orders(session, execution_run, as_of, product_id=None):
    stock = inventory_snapshot(session, INVENTORY_RUN, as_of)
    available = {}
    for row in stock["locations"]:
        key = (row["item_code"], row["facility_id"])
        available[key] = available.get(key, Decimal(0)) + row["available_quantity"]
    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == execution_run.id,
        *([] if product_id is None else [ProductionOrder.product_id == product_id]),
    ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
    funded = []
    for order in orders:
        requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == order.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        ).order_by(ProductionMaterialRequirement.sequence)).all()
        required = {}
        for requirement in requirements:
            item = session.get(InventoryItem, requirement.inventory_item_id)
            key = (item.item_code, requirement.facility_id)
            required[key] = required.get(key, Decimal(0)) + requirement.required_quantity
        if required and all(
            available.get(key, Decimal(0)) >= quantity
            for key, quantity in required.items()
        ):
            funded.append(order)
    return funded


def test_replanning_after_receipts_exposes_elapsed_outsourced_operation(mrp_ready):
    procurement_config = load_procurement_config()
    horizon = HORIZON

    with Session(mrp_ready) as session:
        seed_supplier_commercial_profiles(session, COMPANY, procurement_config)
        session.commit()
        create_procurement_run(
            session, COMPANY, PROCUREMENT_RUN, INVENTORY_RUN,
            "mrp-economics", "balanced", date(2026, 1, 1), horizon,
            3502042, procurement_config,
        )
        session.commit()
        probe_mrp = plan_mrp(
            session, PROBE_MRP, "mrp-orders", "mrp-credit", INVENTORY_RUN,
            INITIAL_AS_OF, horizon, procurement_run_name=PROCUREMENT_RUN,
        )
        assert probe_mrp["proposed_purchase_quantities_by_unit"]
        session.commit()

    with Session(mrp_ready) as session:
        initial_stock, seeded_product_id = _seed_initial_batch_material(
            session, PROBE_MRP,
        )
        session.commit()
    for index, (item_code, facility_id, location_code, quantity) in enumerate(
        initial_stock,
    ):
        with Session(mrp_ready) as session:
            receive_inventory(
                session, INVENTORY_RUN, item_code, facility_id, location_code,
                quantity, Decimal("1.00"), INITIAL_AS_OF,
                f"{SCENARIO}-initial-stock-{index}",
                "Initial physical inventory for one production batch",
            )
    scheduling_config = load_scheduling_config()
    with Session(mrp_ready) as session:
        facility_code = session.scalar(select(FactoryProfile.code).order_by(
            FactoryProfile.code,
        ).limit(1))
        facility_id = session.scalar(select(FactoryProfile.facility_id).where(
            FactoryProfile.code == facility_code,
        ))
        work_centres = session.scalars(select(WorkCentre.code).where(
            WorkCentre.facility_id == facility_id,
        ).order_by(WorkCentre.code)).all()
        session.commit()
    scheduling_config = scheduling_config.model_copy(update={
        "downtime_windows": [
            DowntimeWindow(
                resource_code=resource_code,
                start=datetime(2026, 3, 31, 7),
                end=datetime(2026, 5, 31, 7),
                reason="Planned annual facility maintenance shutdown",
            )
            for resource_code in [facility_code, *work_centres]
        ],
    })

    with Session(mrp_ready) as session:
        initial_mrp = plan_mrp(
            session, INITIAL_MRP, "mrp-orders", "mrp-credit", INVENTORY_RUN,
            INITIAL_AS_OF, horizon, procurement_run_name=PROCUREMENT_RUN,
        )
        assert initial_mrp["proposed_purchase_quantities_by_unit"]
        schedule_production(
            session, INITIAL_SCHEDULE, INITIAL_MRP, INITIAL_AS_OF, horizon,
            config=scheduling_config,
        )
        session.commit()
        create_execution_run(
            session, EXECUTION_RUN, INITIAL_SCHEDULE, release_window_days=90,
        )
        session.commit()
        generation = generate_production_orders(session, EXECUTION_RUN)
        assert generation["production_orders_created"] > 0
        session.commit()
        requisitions = release_mrp_requisitions(
            session, INITIAL_MRP, PROCUREMENT_RUN, INITIAL_AS_OF,
        )
        assert requisitions["created_requisitions"] > 0
        session.commit()
        supplier_selection = select_suppliers(
            session, PROCUREMENT_RUN, procurement_config,
        )
        assert supplier_selection["supplier_allocations"] > 0
        session.commit()
        purchase_orders = generate_purchase_orders(session, PROCUREMENT_RUN)
        assert purchase_orders["purchase_orders"] > 0
        session.commit()

    with Session(mrp_ready) as session:
        execution_run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == EXECUTION_RUN,
        ))
        orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == execution_run.id,
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        operations = session.scalars(select(ProductionOrderOperation).where(
            ProductionOrderOperation.production_order_id.in_(
                [order.id for order in orders],
            ),
        ).order_by(
            ProductionOrderOperation.production_order_id,
            ProductionOrderOperation.sequence,
        )).all()
        operations_by_order = {}
        for operation in operations:
            operations_by_order.setdefault(
                operation.production_order_id, [],
            ).append(operation)
        assert not any(
            order_operations and all(
                operation.planned_start_at is not None
                and operation.planned_start_at.date() >= REVISION_EFFECTIVE
                for operation in order_operations
            )
            for order_operations in operations_by_order.values()
        ), "the procurement lead time leaves no initial order with wholly future operations"
        initial_candidates = _fundable_orders(
            session, execution_run, INITIAL_AS_OF, seeded_product_id,
        )
        assert initial_candidates
        initial_order = initial_candidates[0]
        initial_reference = initial_order.reference
        initial_quantity = initial_order.expected_good_output
        assert (initial_order.planned_start_at.date() - INITIAL_AS_OF).days <= 90
        session.commit()
        initial_release = release_production_orders(
            session, EXECUTION_RUN, INITIAL_AS_OF,
            order_references=[initial_reference],
        )
        assert initial_release["orders_released"] == 1
        session.commit()

    with Session(mrp_ready) as session:
        delivery_simulation = simulate_deliveries(
            session, PROCUREMENT_RUN, RECEIPT_AS_OF,
        )
        session.commit()
        assert delivery_simulation["new_delivery_events"] > 0
    with Session(mrp_ready) as session:
        receipt_posting = process_goods_receipts(
            session, PROCUREMENT_RUN, RECEIPT_AS_OF,
        )
        assert receipt_posting["goods_receipts_posted"] > 0
        procurement = session.scalar(select(ProcurementRun).where(
            ProcurementRun.name == PROCUREMENT_RUN,
        ))
        receipts = session.scalars(select(GoodsReceipt).where(
            GoodsReceipt.run_id == procurement.id,
            GoodsReceipt.actual_date <= RECEIPT_AS_OF,
        ).order_by(GoodsReceipt.actual_date, GoodsReceipt.id)).all()
        accepted_quantity = sum(
            (row.accepted_quantity for row in receipts), Decimal(0),
        )
        assert accepted_quantity > 0
        session.commit()

    with Session(mrp_ready) as session:
        revised_mrp = plan_mrp(
            session, f"{SCENARIO}-mrp-2", "mrp-orders", "mrp-credit",
            INVENTORY_RUN, REVISION_EFFECTIVE, horizon,
            procurement_run_name=PROCUREMENT_RUN,
            execution_run_name=EXECUTION_RUN,
        )
        session.commit()
        revised_schedule_name = f"{SCENARIO}-schedule-2"
        schedule_production(
            session, revised_schedule_name, f"{SCENARIO}-mrp-2",
            REVISION_EFFECTIVE, horizon, execution_run_name=EXECUTION_RUN,
        )
        session.commit()
        activation = create_execution_plan_revision(
            session, EXECUTION_RUN, f"{SCENARIO}-mrp-2",
            revised_schedule_name, REVISION_EFFECTIVE,
        )
        assert activation["revision_number"] == 2
        session.commit()
        revised_generation = generate_production_orders(session, EXECUTION_RUN)
        assert revised_generation["production_orders_created"] > 0
        session.commit()

    with Session(mrp_ready) as session:
        run = session.scalar(select(ManufacturingExecutionRun).where(
            ManufacturingExecutionRun.name == EXECUTION_RUN,
        ))
        execution_config = ExecutionConfig.model_validate_json(run.config_json)
        revisions = session.scalars(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
        ).order_by(ExecutionPlanRevision.revision_number)).all()
        assert [(row.revision_number, row.effective_date) for row in revisions] == [
            (1, INITIAL_AS_OF), (2, REVISION_EFFECTIVE),
        ]
        schedule = session.scalar(select(SchedulingRun).where(
            SchedulingRun.name == revised_schedule_name,
        ))
        schedule_validation = validate_schedule(session, schedule.id)
        assert schedule_validation["valid"], schedule_validation["violations"]
        execution_validation = validate_production_execution(
            session, EXECUTION_RUN, REVISION_EFFECTIVE,
        )
        assert execution_validation["valid"], execution_validation["violations"]
        capacity = capacity_commitment_snapshot(
            session, EXECUTION_RUN, REVISION_EFFECTIVE,
        )
        assert not capacity["unresolved_elapsed_commitments"]
        released_commitments = _released_commitments(
            session, run, REVISION_EFFECTIVE,
        )
        commitments = production_commitments(
            session, EXECUTION_RUN, REVISION_EFFECTIVE,
        )
        reservations_before = session.scalar(select(func.count(
            ProductionMaterialReservation.id,
        )))
        revision_two_orders = session.scalars(select(ProductionOrder).where(
            ProductionOrder.execution_run_id == run.id,
            ProductionOrder.plan_revision_id == revisions[1].id,
        ).order_by(ProductionOrder.planned_start_at, ProductionOrder.reference)).all()
        eligible = []
        failures = {}
        for order in revision_two_orders:
            if order.planned_start_at.date() < REVISION_EFFECTIVE:
                failures[order.reference] = "scheduled_start_before_effective_date"
                continue
            commercial_blockers = _commercial_blockers(
                session, run, order, REVISION_EFFECTIVE,
            )
            pegging = session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == order.id,
            )).all()
            proposed = dict(released_commitments)
            for link in pegging:
                proposed[link.order_line_id] = (
                    proposed.get(link.order_line_id, Decimal(0))
                    + link.allocated_good_quantity
                )
            excess = _commitment_excess(
                session,
                {line_id: proposed[line_id] for line_id in {
                    link.order_line_id for link in pegging
                }},
                REVISION_EFFECTIVE,
            )
            allocation, shortages = _allocate_requirements(
                session, run, order, REVISION_EFFECTIVE, execution_config,
            )
            if not commercial_blockers and not excess and allocation and not shortages:
                eligible.append(order)
                break
            failures[order.reference] = {
                "commercial": commercial_blockers,
                "commercial_excess": excess,
                "material_shortages": shortages,
            }
        assert eligible, {
            "revised_mrp": revised_mrp,
            "candidate_count": len(revision_two_orders),
            "reasons": failures,
        }
        additional_quantity = eligible[0].expected_good_output
        assert additional_quantity > 0
        assert validate_production_execution(
            session, EXECUTION_RUN, REVISION_EFFECTIVE,
        )["valid"]
        assert revised_release_capability("sqlite")["release_enabled"] is False
        assert session.scalar(select(func.count(ProductionMaterialReservation.id))) == (
            reservations_before
        )
        assert session.scalar(select(ProductionOrder.status).where(
            ProductionOrder.id == eligible[0].id,
        )) != "released"
        assert commitments["lines"]

        initial_order_for_trace = session.scalar(select(ProductionOrder).where(
            ProductionOrder.reference == initial_reference,
        ))
        assert initial_order_for_trace is not None
        selected_orders = [initial_order_for_trace, eligible[0]]
        order_chronology = []
        for selected in selected_orders:
            pegging = session.scalars(select(ProductionOrderPegging).where(
                ProductionOrderPegging.production_order_id == selected.id,
            )).all()
            source_lines = [
                session.get(SalesOrderLine, row.order_line_id) for row in pegging
            ]
            source_orders = {
                row.order_id: session.get(SalesOrder, row.order_id) for row in pegging
            }
            credit_decisions = [
                session.scalar(select(CreditDecision).where(
                    CreditDecision.order_id == order.id,
                    CreditDecision.status == "approved",
                ).order_by(CreditDecision.decision_date.desc()).limit(1))
                for order in source_orders.values()
            ]
            assert source_lines and all(source_orders.values())
            assert all(decision is not None for decision in credit_decisions)
            order_operations = session.scalars(select(ProductionOrderOperation).where(
                ProductionOrderOperation.production_order_id == selected.id,
            ).order_by(ProductionOrderOperation.sequence)).all()
            assert order_operations
            if selected.plan_revision_id == revisions[1].id:
                assert all(
                    operation.planned_start_at is not None
                    and operation.planned_start_at.date() >= REVISION_EFFECTIVE
                    for operation in order_operations
                )
            order_chronology.append({
                "production_order": selected.reference,
                "planned_start": selected.planned_start_at.isoformat(),
                "planned_finish": selected.planned_completion_at.isoformat(),
                "production_quantity": str(selected.expected_good_output),
                "release_date": INITIAL_AS_OF.isoformat()
                if selected.plan_revision_id == revisions[0].id else None,
                "release_status": "released"
                if selected.plan_revision_id == revisions[0].id
                else "not_released_backend_gate_active",
                "sales_orders": [{
                    "reference": source_orders[row.order_id].reference,
                    "accepted_date": source_orders[row.order_id].created_date.isoformat(),
                    "requested_delivery_date": row.requested_delivery_date.isoformat(),
                } for row in source_lines],
                "credit_approval_dates": [
                    decision.decision_date.isoformat() for decision in credit_decisions
                ],
                "operations": [{
                    "sequence": operation.sequence,
                    "operation": operation.operation_code,
                    "outsourced": operation.outsourced,
                    "start": None if operation.planned_start_at is None
                    else operation.planned_start_at.isoformat(),
                    "finish": None if operation.planned_completion_at is None
                    else operation.planned_completion_at.isoformat(),
                } for operation in order_operations],
            })

        elapsed_operations = [
            {
                "production_order": order.reference,
                "sequence": operation.sequence,
                "operation": operation.operation_code,
                "outsourced": operation.outsourced,
                "planned_start": operation.planned_start_at.isoformat(),
                "planned_finish": operation.planned_completion_at.isoformat(),
                "unresolved_at_revision": REVISION_EFFECTIVE.isoformat(),
            }
            for order in [initial_order_for_trace]
            for operation in session.scalars(select(ProductionOrderOperation).where(
                ProductionOrderOperation.production_order_id == order.id,
            ).order_by(ProductionOrderOperation.sequence))
            if operation.planned_completion_at is not None
            and operation.planned_completion_at.date() < REVISION_EFFECTIVE
        ]
        assert elapsed_operations, "scenario must expose the elapsed execution-evidence blocker"

        procurement = session.scalar(select(ProcurementRun).where(
            ProcurementRun.name == PROCUREMENT_RUN,
        ))
        requisitions = session.scalars(select(PurchaseRequisition).where(
            PurchaseRequisition.run_id == procurement.id,
        )).all()
        purchase_lines = session.scalars(select(PurchaseOrderLine).where(
            PurchaseOrderLine.run_id == procurement.id,
        )).all()
        accepted_receipts = session.scalars(select(GoodsReceipt).where(
            GoodsReceipt.run_id == procurement.id,
            GoodsReceipt.actual_date <= RECEIPT_AS_OF,
            GoodsReceipt.accepted_quantity > 0,
        )).all()
        material_plan_runs = session.scalars(select(MRPRun).where(
            MRPRun.name.in_([INITIAL_MRP, f"{SCENARIO}-mrp-2"]),
        )).all()
        material_need_dates = [
            row.need_date
            for material_plan_run in material_plan_runs
            for row in session.scalars(select(MRPMaterialPlan).where(
                MRPMaterialPlan.mrp_run_id == material_plan_run.id,
            )).all()
        ]
        assert material_need_dates
        schedule_periods = session.scalars(select(ScheduleCapacityPeriod).where(
            ScheduleCapacityPeriod.schedule_run_id == schedule.id,
        )).all()
        assert all(
            row.allocated_hours + row.committed_hours <= row.practical_capacity_hours
            for row in schedule_periods
        )
        inventory_at_revision = inventory_snapshot(
            session, INVENTORY_RUN, REVISION_EFFECTIVE,
        )
        initial_requirements = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == initial_order_for_trace.id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        )).all()
        initial_item_codes = {
            session.get(InventoryItem, row.inventory_item_id).item_code
            for row in initial_requirements
        }
        inventory_at_initial_release = inventory_snapshot(
            session, INVENTORY_RUN, INITIAL_AS_OF,
        )
        initial_stock_by_item = {}
        for row in inventory_at_initial_release["locations"]:
            if row["item_code"] not in initial_item_codes:
                continue
            balance = initial_stock_by_item.setdefault(row["item_code"], {
                "physical_quantity": Decimal(0),
                "reserved_quantity": Decimal(0),
                "available_quantity": Decimal(0),
            })
            balance["physical_quantity"] += row["quantity"]
            balance["reserved_quantity"] += row["reserved_quantity"]
            balance["available_quantity"] += row["available_quantity"]
        additional_materials = session.scalars(select(ProductionMaterialRequirement).where(
            ProductionMaterialRequirement.production_order_id == eligible[0].id,
            ProductionMaterialRequirement.requirement_type.in_(
                ("raw_material", "purchased_component"),
            ),
        )).all()
        additional_material_codes = {
            session.get(InventoryItem, row.inventory_item_id).item_code
            for row in additional_materials
        }
        available_by_item = {}
        for row in inventory_at_revision["locations"]:
            if row["item_code"] not in additional_material_codes:
                continue
            available_by_item[row["item_code"]] = (
                available_by_item.get(row["item_code"], Decimal(0))
                + row["available_quantity"]
            )
        capacity_totals = {}
        for resource_type in {"machine", "labour"}:
            resource_periods = [
                row for row in schedule_periods
                if row.resource_type == resource_type
            ]
            capacity_totals[resource_type] = {
                "period_count": len(resource_periods),
                "practical_hours": str(sum(
                    (row.practical_capacity_hours for row in resource_periods),
                    Decimal(0),
                )),
                "allocated_hours": str(sum(
                    (row.allocated_hours for row in resource_periods), Decimal(0),
                )),
                "committed_hours": str(sum(
                    (row.committed_hours for row in resource_periods), Decimal(0),
                )),
            }
        print("PART4R CHRONOLOGY", {
            "sales_order_acceptance_and_credit": order_chronology,
            "mrp_effective_dates": [
                row.as_of_date.isoformat() for row in material_plan_runs
            ],
            "material_requirement_date_range": [
                min(material_need_dates).isoformat(),
                max(material_need_dates).isoformat(),
            ],
            "purchase_requisition_date_range": [
                min(row.request_date for row in requisitions).isoformat(),
                max(row.required_date for row in requisitions).isoformat(),
            ],
            "purchase_order_date_range": [
                min(row.order_date for row in purchase_lines).isoformat(),
                max(row.expected_date for row in purchase_lines).isoformat(),
            ],
            "accepted_receipts": {
                "count": len(accepted_receipts),
                "accepted_quantity": str(sum(
                    (row.accepted_quantity for row in accepted_receipts), Decimal(0),
                )),
                "actual_date_range": [
                    min(row.actual_date for row in accepted_receipts).isoformat(),
                    max(row.actual_date for row in accepted_receipts).isoformat(),
                ],
            },
            "initial_physical_stock_at_release": initial_stock_by_item,
            "available_physical_material_at_revision": available_by_item,
            "capacity": capacity_totals,
            "capacity_unresolved_elapsed_commitments": len(
                capacity["unresolved_elapsed_commitments"],
            ),
            "elapsed_released_operations_without_execution_evidence": elapsed_operations,
            "revision_effective_date": REVISION_EFFECTIVE.isoformat(),
            "revised_release_attempt": (
                "not invoked; unresolved elapsed operation and backend safety gate remain active"
            ),
        })
        print("PART4R PARTIAL ASSESSMENT", {
            "initial_released_order": initial_reference,
            "initial_released_quantity": str(initial_quantity),
            "accepted_receipts": len(receipts),
            "accepted_receipt_quantity": str(accepted_quantity),
            "revision_effective_date": REVISION_EFFECTIVE.isoformat(),
            "additional_order": eligible[0].reference,
            "additional_commercial_material_capacity_candidate_quantity": str(
                additional_quantity,
            ),
            "additional_fully_eligible_quantity": "0",
            "additional_release_blocker": "unresolved_elapsed_released_operation",
            "additional_order_start": eligible[0].planned_start_at.isoformat(),
            "capacity_period_count": len(capacity["period_totals"]),
            "commercial_commitment_line_count": len(commitments["lines"]),
            "new_reservations_during_readiness_check": 0,
            "backend_gate_active": True,
        })
