"""Reproducible, dated material requirements planning."""

import hashlib
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.credit_models import CreditDecision, CreditManualOverride, CreditRun
from enterprisesim.commercial.demand_models import CompanySimulationRun
from enterprisesim.commercial.events import customer_state_at
from enterprisesim.commercial.order_models import (
    OrderRun,
    SalesOrder,
    SalesOrderCancellation,
    SalesOrderEvent,
    SalesOrderLine,
)
from enterprisesim.commercial.orders import checked_order_run
from enterprisesim.execution.commitments import production_commitments
from enterprisesim.execution.models import ManufacturingExecutionRun
from enterprisesim.inventory.models import InventoryItem, InventoryRun
from enterprisesim.inventory.reports import inventory_snapshot
from enterprisesim.manufacturing.active import resolve
from enterprisesim.manufacturing.design_comparison import product_operations
from enterprisesim.manufacturing.models import (
    BomLine,
    BomVersion,
    Material,
    ProductProfile,
    WorkCentre,
)
from enterprisesim.models import Company, Facility, Product, ProductDivision
from enterprisesim.mrp.config import MRPConfig, config_fingerprint, load_mrp_config
from enterprisesim.mrp.models import (
    MRPCommitmentSnapshot,
    MRPOrderLine,
    MRPOperationPlan,
    MRPMaterialPlan,
    MRPProductionPlan,
    MRPRelease,
    MRPResalePlan,
    MRPRun,
    MRPServicePlan,
)
from enterprisesim.procurement.models import (
    GoodsReceipt,
    InventoryReceiptPosting,
    ProcurementRun,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseOrderLineEvent,
)
from enterprisesim.procurement.service import create_requisition_in_transaction

D = Decimal
ZERO = D(0)
CENT = D(".01")


def _week(when: date) -> date:
    return when - timedelta(days=when.weekday())


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _ceil_multiple(value: Decimal, increment: Decimal) -> Decimal:
    if value <= 0:
        return ZERO
    return (value / increment).to_integral_value(rounding=ROUND_CEILING) * increment


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _line_and_order_population(
    session: Session,
    order_run: OrderRun,
    credit_run: CreditRun,
    as_of: date,
    horizon: date,
    company_run: CompanySimulationRun,
) -> tuple[list[dict[str, object]], dict[int, str], list[dict[str, object]]]:
    decisions = session.scalars(
        select(CreditDecision)
        .where(CreditDecision.run_id == credit_run.id, CreditDecision.decision_date <= as_of)
        .order_by(CreditDecision.decision_date, CreditDecision.sequence, CreditDecision.id)
    ).all()
    latest: dict[int, CreditDecision] = {}
    for decision in decisions:
        prior = latest.get(decision.order_id)
        if prior is None or (decision.decision_date, decision.sequence, decision.id) > (
            prior.decision_date, prior.sequence, prior.id
        ):
            latest[decision.order_id] = decision

    orders = session.scalars(
        select(SalesOrder)
        .where(SalesOrder.run_id == order_run.id, SalesOrder.created_date <= as_of)
        .order_by(SalesOrder.created_date, SalesOrder.reference, SalesOrder.id)
    ).all()
    order_by_id = {order.id: order for order in orders}
    credit_status_by_order = {
        order.id: "approved" if order.initial_credit_status == "released" else "pending"
        for order in orders
    }
    credit_facts: dict[int, list[tuple[date, int, int, int, str, list[str]]]] = defaultdict(list)
    if order_by_id:
        for event in session.scalars(
            select(SalesOrderEvent).where(
                SalesOrderEvent.order_id.in_(order_by_id),
                SalesOrderEvent.event_type == "credit_status",
                SalesOrderEvent.event_date <= as_of,
            )
        ):
            status = (
                "approved" if event.value == "released"
                else "held" if event.value == "on_hold"
                else "pending"
            )
            credit_facts[event.order_id].append((
                event.event_date, 1, 0, event.id, status,
                ["commercial_credit_status_event"],
            ))
        for override in session.scalars(
            select(CreditManualOverride).where(
                CreditManualOverride.run_id == credit_run.id,
                CreditManualOverride.order_id.in_(order_by_id),
                CreditManualOverride.decision_date <= as_of,
            )
        ):
            credit_facts[override.order_id].append((
                override.decision_date, 2, 0, override.id, override.status,
                ["manual_override"],
            ))
        for decision in decisions:
            if decision.order_id in order_by_id:
                credit_facts[decision.order_id].append((
                    decision.decision_date, 0, decision.sequence, decision.id,
                    decision.status, json.loads(decision.reason_codes_json),
                ))
        for order_id, facts in credit_facts.items():
            credit_status_by_order[order_id] = sorted(facts)[-1][4]

    line_rows = session.scalars(
        select(SalesOrderLine)
        .where(SalesOrderLine.order_id.in_(order_by_id))
        .order_by(SalesOrderLine.order_id, SalesOrderLine.id)
    ).all() if orders else []
    cancellation_rows = session.scalars(
        select(SalesOrderCancellation)
        .where(
            SalesOrderCancellation.order_line_id.in_([line.id for line in line_rows]),
            SalesOrderCancellation.event_date <= as_of,
        )
        .order_by(SalesOrderCancellation.event_date, SalesOrderCancellation.id)
    ).all() if line_rows else []
    cancelled_by_line: dict[int, int] = defaultdict(int)
    for cancellation in cancellation_rows:
        cancelled_by_line[cancellation.order_line_id] += cancellation.quantity
    lines_by_order: dict[int, list[SalesOrderLine]] = defaultdict(list)
    for line in line_rows:
        lines_by_order[line.order_id].append(line)

    state_date = min(as_of, company_run.end_date)
    state_by_customer: dict[int, dict] = {}
    rows: list[dict[str, object]] = []
    decision_facts: list[dict[str, object]] = []
    for order in orders:
        decision = latest.get(order.id)
        status = credit_status_by_order[order.id]
        latest_fact = sorted(credit_facts.get(order.id, []))[-1] if credit_facts.get(order.id) else None
        reasons = [] if latest_fact is None else latest_fact[5]
        if order.customer_id not in state_by_customer:
            state_by_customer[order.customer_id] = customer_state_at(
                session, company_run.id, order.customer_id, state_date,
            )
        state = state_by_customer[order.customer_id]
        changed_risk = decision is not None and state["credit_risk"] != decision.risk_classification
        review_required = (
            "commercial_commitment_review" in reasons
            or bool(state["credit_restricted"])
            or bool(changed_risk)
        )
        if review_required and status == "approved":
            eligibility = "review_required"
            if bool(state["credit_restricted"]):
                reasons = [*reasons, "customer_credit_restricted"]
            if changed_risk:
                reasons = [*reasons, "customer_risk_changed"]
        else:
            eligibility = status
        decision_facts.append({
            "order_id": order.id,
            "decision_id": None if decision is None else decision.id,
            "decision_date": None if decision is None else decision.decision_date,
            "status": status,
            "status_source": (
                "initial_order" if latest_fact is None
                else ("credit_decision", "order_event", "manual_override")[latest_fact[1]]
            ),
            "status_effective_date": None if latest_fact is None else latest_fact[0],
            "reason_codes": reasons,
            "eligibility": eligibility,
        })
        for line in lines_by_order[order.id]:
            cancelled = cancelled_by_line[line.id]
            outstanding = line.ordered_quantity - cancelled
            if outstanding < 0:
                raise ValueError(f"order quantity invariant violated: {order.reference}")
            if outstanding == 0:
                continue
            cancelled_value = _money(line.frozen_gbp_total * D(cancelled) / D(line.ordered_quantity))
            unit_cost = (
                None if line.estimated_standard_cost_gbp is None
                else line.estimated_standard_cost_gbp
            )
            need_date = line.requested_delivery_date
            in_horizon = need_date <= horizon
            current_eligibility = eligibility
            line_reasons = list(reasons)
            if not in_horizon:
                line_reasons.append("outside_planning_horizon")
            rows.append({
                "order": order,
                "line": line,
                "status": current_eligibility,
                "credit_status": status,
                "reasons": line_reasons,
                "outstanding": D(outstanding),
                "commitment_gbp": line.frozen_gbp_total - cancelled_value,
                "standard_cost_gbp": unit_cost,
                "need_date": need_date,
                "in_horizon": in_horizon,
                "state": state,
            })
    return rows, {order_id: fact["eligibility"] for order_id, fact in
                  ((fact["order_id"], fact) for fact in decision_facts)}, decision_facts


def _inventory_and_incoming(
    session: Session,
    inventory_run: InventoryRun,
    procurement_run: ProcurementRun | None,
    as_of: date,
    horizon: date,
) -> tuple[list[dict[str, object]], dict[tuple[int, int, date], Decimal], list[dict]]:
    snapshot = inventory_snapshot(session, inventory_run.run_key, as_of)
    stock_rows = snapshot["locations"]
    item_map = {
        row.id: row for row in session.scalars(
            select(InventoryItem).where(InventoryItem.company_id == inventory_run.company_id)
        )
    }
    incoming: dict[tuple[int, int, date], Decimal] = defaultdict(Decimal)
    supply_facts: list[dict] = []
    if procurement_run is None:
        return stock_rows, incoming, supply_facts

    lines = session.scalars(
        select(PurchaseOrderLine)
        .where(PurchaseOrderLine.run_id == procurement_run.id, PurchaseOrderLine.order_date <= as_of)
        .order_by(PurchaseOrderLine.expected_date, PurchaseOrderLine.reference)
    ).all()
    posted_receipts = set(session.scalars(select(InventoryReceiptPosting.goods_receipt_id)))
    for line in lines:
        item = item_map[line.inventory_item_id]
        order = session.get(PurchaseOrder, line.order_id)
        receipts = session.scalars(
            select(GoodsReceipt).where(
                GoodsReceipt.line_id == line.id,
                GoodsReceipt.actual_date <= as_of,
                GoodsReceipt.simulated_at <= as_of,
            ).order_by(GoodsReceipt.actual_date, GoodsReceipt.id)
        ).all()
        cancellations = session.scalars(
            select(PurchaseOrderLineEvent).where(
                PurchaseOrderLineEvent.line_id == line.id,
                PurchaseOrderLineEvent.event_date <= as_of,
            )
        ).all()
        delivered_total = sum((receipt.delivered_quantity for receipt in receipts), ZERO)
        cancelled_total = sum((event.quantity for event in cancellations), ZERO)
        if delivered_total + cancelled_total > line.ordered_quantity:
            raise ValueError(f"procurement quantity invariant violated: {line.reference}")
        for receipt in receipts:
            if receipt.id in posted_receipts or receipt.accepted_quantity == 0:
                continue
            arrival_week = _week(max(receipt.actual_date, as_of))
            if arrival_week <= _week(horizon):
                incoming[(item.id, order.facility_id, arrival_week)] += receipt.accepted_quantity
                supply_facts.append({
                    "line_id": line.id, "receipt_id": receipt.id,
                    "date": receipt.actual_date, "quantity": receipt.accepted_quantity,
                    "source": "delivered_unposted",
                })
        remaining = line.ordered_quantity - delivered_total - cancelled_total
        expected_date = max(line.expected_date, as_of)
        if remaining > 0 and expected_date <= horizon:
            arrival_week = _week(expected_date)
            incoming[(item.id, order.facility_id, arrival_week)] += remaining
            supply_facts.append({
                "line_id": line.id, "date": expected_date,
                "quantity": remaining, "source": "open_purchase_order",
            })
    return stock_rows, incoming, supply_facts


def _item_policies(config: MRPConfig, material: Material) -> tuple[Decimal, Decimal, Decimal]:
    override = config.item_overrides.get(material.code)
    multiplier = (
        override.safety_stock_multiplier if override is not None
        else config.default_safety_stock_multiplier
    )
    minimum = (
        override.minimum_order_quantity if override is not None
        else config.default_minimum_order_quantity
    )
    increment = override.order_increment if override is not None else config.default_order_increment
    if material.category in config.critical_material_categories:
        multiplier *= config.critical_material_multiplier
    return multiplier, minimum, increment


def _manufacturing_inputs(
    session: Session,
    product: Product,
    profile: ProductProfile,
    division: ProductDivision,
    revision_snapshot,
    start_quantity: Decimal,
    output_quantity: Decimal,
    effective_date: date,
) -> tuple[Decimal, list[dict], list[tuple[BomLine, Material, Decimal]]]:
    route = product_operations(
        session, revision_snapshot.design_config, revision_snapshot.design_name,
        product, profile, division,
    )
    route_yield = D(1)
    for operation in route:
        route_yield *= D(str(operation.yield_fraction))
    if not D(0) < route_yield <= D(1):
        raise ValueError(f"invalid total route yield for {profile.sku}")
    centre_by_code = {
        centre.code: centre for centre in session.scalars(select(WorkCentre))
    }
    facility_code = next((
        centre.code.split("-")[0] for centre in centre_by_code.values()
        if centre.facility_id == profile.facility_id
    ), None)
    if facility_code is None:
        raise ValueError(f"manufacturing facility is missing for {profile.sku}")

    operation_rows: list[dict] = []
    machine_total = ZERO
    labour_total = ZERO
    for index, operation in enumerate(route):
        downstream_yield = D(1)
        for following in route[index:]:
            downstream_yield *= D(str(following.yield_fraction))
        machine_per_good = (
            D(str(operation.machine_hours)) + D(str(operation.setup_hours)) / D(profile.batch_size)
        ) / downstream_yield
        labour_per_good = (
            D(str(operation.labour_hours)) + D(str(operation.setup_hours)) / D(profile.batch_size)
        ) / downstream_yield
        operation_code = f"{facility_code}-{operation.centre}"
        centre = centre_by_code.get(operation_code)
        outsourced = operation.centre in revision_snapshot.design_config.designs[
            revision_snapshot.design_name
        ].outsourced_centres
        if not outsourced and centre is None:
            raise ValueError(f"work centre is missing for active route operation {operation_code}")
        machine = ZERO if outsourced else machine_per_good * output_quantity
        labour = ZERO if outsourced else labour_per_good * output_quantity
        machine_total += machine
        labour_total += labour
        operation_rows.append({
            "code": operation_code, "work_centre_id": None if centre is None else centre.id,
            "machine": machine, "labour": labour, "outsourced": outsourced,
            "service_units": (
                start_quantity / downstream_yield if outsourced else ZERO
            ),
        })

    bom = session.scalar(
        select(BomVersion)
        .where(
            BomVersion.product_id == product.id,
            BomVersion.effective_from <= effective_date,
            (BomVersion.effective_to.is_(None) | (BomVersion.effective_to >= effective_date)),
        )
        .order_by(BomVersion.effective_from.desc(), BomVersion.id.desc())
        .limit(1)
    )
    if bom is None:
        raise ValueError(f"active BOM is missing for {profile.sku}")
    material_rows: list[tuple[BomLine, Material, Decimal]] = []
    for line, material in session.execute(
        select(BomLine, Material).join(Material, Material.id == BomLine.material_id)
        .where(BomLine.bom_id == bom.id).order_by(Material.code)
    ):
        if line.unit != material.unit:
            raise ValueError(f"BOM unit mismatch for {profile.sku} and {material.code}")
        quantity = start_quantity * line.quantity / (D(1) - line.scrap_rate)
        material_rows.append((line, material, quantity))
    return route_yield, operation_rows, material_rows


def plan_mrp(
    session: Session,
    name: str,
    order_run_name: str,
    credit_run_name: str,
    inventory_run_key: str,
    as_of: date,
    horizon: date,
    *,
    procurement_run_name: str | None = None,
    execution_run_name: str | None = None,
    config: MRPConfig | None = None,
) -> dict[str, object]:
    """Create an immutable planning snapshot without physical reservations or stock moves."""
    config = config or load_mrp_config()
    if not name.strip() or len(name) > 100 or horizon < as_of:
        raise ValueError("invalid MRP run name or planning dates")
    if (horizon - as_of).days > config.maximum_horizon_days:
        raise ValueError("MRP horizon exceeds the configured maximum")
    with session.begin():
        execution_run = None
        if execution_run_name is not None:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            execution_run = session.scalar(select(ManufacturingExecutionRun).where(
                ManufacturingExecutionRun.name == execution_run_name
            ).with_for_update())
            if execution_run is None:
                raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
        order_run = checked_order_run(session, order_run_name)
        credit_run = session.scalar(select(CreditRun).where(CreditRun.name == credit_run_name))
        if credit_run is None or credit_run.order_run_id != order_run.id:
            raise ValueError("credit run must belong to the selected sales order run")
        company_run = session.get(CompanySimulationRun, order_run.company_run_id)
        company = session.get(Company, company_run.company_id) if company_run is not None else None
        if company_run is None or company is None:
            raise ValueError("sales order company run is missing")
        revision, manufacturing_snapshot = resolve(session, company.name)
        if revision.id != company_run.manufacturing_revision_id:
            raise ValueError("active manufacturing revision differs from the commercial run")
        inventory_run = session.scalar(select(InventoryRun).where(
            InventoryRun.run_key == inventory_run_key, InventoryRun.company_id == company.id
        ))
        if inventory_run is None:
            raise ValueError(f"inventory run not found for company: {inventory_run_key}")
        if inventory_run.run_type == "opening":
            raise ValueError("2021 opening inventory cannot supply 2026 MRP demand")
        if inventory_run.start_date > as_of or (
            inventory_run.end_date is not None and inventory_run.end_date < as_of
        ):
            raise ValueError("inventory snapshot does not contain the MRP as-of date")
        if execution_run is not None and (
            execution_run.inventory_run_id != inventory_run.id
            or execution_run.company_id != company.id
            or execution_run.sales_order_run_id != order_run.id
            or execution_run.credit_run_id != credit_run.id
            or execution_run.manufacturing_revision_id != revision.id
        ):
            raise ValueError("execution run must match the MRP inventory and commercial lineage")
        commitment_snapshot = None
        committed_by_line: dict[int, Decimal] = {}
        if execution_run is not None:
            order_ids = session.scalars(select(SalesOrder.id).where(
                SalesOrder.run_id == order_run.id,
            ).order_by(SalesOrder.id)).all()
            if order_ids:
                session.scalars(select(SalesOrder).where(
                    SalesOrder.id.in_(order_ids),
                ).order_by(SalesOrder.id).with_for_update()).all()
            line_ids = session.scalars(select(SalesOrderLine.id).join(
                SalesOrder, SalesOrder.id == SalesOrderLine.order_id
            ).where(SalesOrder.run_id == order_run.id).order_by(SalesOrderLine.id)).all()
            if line_ids:
                session.scalars(select(SalesOrderLine).where(SalesOrderLine.id.in_(line_ids))
                                .order_by(SalesOrderLine.id).with_for_update()).all()
            commitment_snapshot = production_commitments(session, execution_run.name, as_of)
            committed_by_line = {
                line["order_line_id"]: D(line["eligible_quantity"])
                for line in commitment_snapshot["lines"]
            }
        procurement_run = None
        if procurement_run_name is not None:
            procurement_run = session.scalar(select(ProcurementRun).where(
                ProcurementRun.name == procurement_run_name
            ))
            if (procurement_run is None or procurement_run.company_id != company.id
                    or procurement_run.inventory_run_id != inventory_run.id):
                raise ValueError("procurement run must belong to the company and selected inventory branch")
            if procurement_run.start_date > as_of:
                raise ValueError("procurement run begins after the MRP as-of date")

        config_json = json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        config_hash = config_fingerprint(config)
        rows, _, decision_facts = _line_and_order_population(
            session, order_run, credit_run, as_of, horizon, company_run,
        )
        inventory_rows, incoming, supply_facts = _inventory_and_incoming(
            session, inventory_run, procurement_run, as_of, horizon,
        )
        input_fact = {
            "planner_version": "mrp-cost-reconciliation-v2",
            "order_run": [order_run.id, order_run.input_hash, order_run.manufacturing_hash],
            "credit_run": [credit_run.id, credit_run.input_hash],
            "decisions": decision_facts,
            "order_lines": [
                [row["order"].id, row["line"].id, row["line"].ordered_quantity,
                 row["outstanding"], row["line"].requested_delivery_date,
                 row["status"], row["credit_status"]]
                for row in rows
            ],
            "inventory_run": [inventory_run.id, inventory_run.run_key],
            "inventory_as_of": inventory_rows,
            "procurement_run": None if procurement_run is None else procurement_run.id,
            "procurement_supply": supply_facts,
            "manufacturing_revision": revision.digest,
            "config_hash": config_hash,
            "dates": [as_of, horizon],
        }
        if commitment_snapshot is not None:
            input_fact["production_commitments"] = commitment_snapshot
        input_hash = hashlib.sha256(_json(input_fact).encode("utf-8")).hexdigest()
        existing = session.scalar(select(MRPRun).where(MRPRun.name == name))
        if existing is not None:
            expected = (
                existing.order_run_id == order_run.id,
                existing.credit_run_id == credit_run.id,
                existing.inventory_run_id == inventory_run.id,
                existing.procurement_run_id == (None if procurement_run is None else procurement_run.id),
                existing.as_of_date == as_of,
                existing.horizon_date == horizon,
                existing.config_hash == config_hash,
                existing.input_hash == input_hash,
            )
            if not all(expected):
                raise ValueError("MRP run name already exists with different inputs")
            return _summary_for_run(session, existing, replay=True)

        mrp_run = MRPRun(
            name=name, company_id=company.id, order_run_id=order_run.id,
            credit_run_id=credit_run.id, inventory_run_id=inventory_run.id,
            procurement_run_id=None if procurement_run is None else procurement_run.id,
            manufacturing_revision_id=revision.id, as_of_date=as_of, horizon_date=horizon,
            config_version=config.version, config_hash=config_hash, config_json=config_json,
            input_hash=input_hash, status="planned",
        )
        session.add(mrp_run)
        session.flush()
        if commitment_snapshot is not None:
            session.add(MRPCommitmentSnapshot(
                mrp_run_id=mrp_run.id,
                execution_run_id=execution_run.id,
                snapshot_json=_json(commitment_snapshot),
            ))

        product_data = {
            product.id: (product, profile, division)
            for product, profile, division in session.execute(
                select(Product, ProductProfile, ProductDivision)
                .join(ProductProfile, ProductProfile.product_id == Product.id)
                .join(ProductDivision, ProductDivision.id == Product.division_id)
                .where(ProductDivision.company_id == company.id)
            )
        }
        stock_by_item_facility: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
        inventory_value_by_item_facility: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
        item_by_code = {
            item.item_code: item for item in session.scalars(
                select(InventoryItem).where(InventoryItem.company_id == company.id)
            )
        }
        for stock in inventory_rows:
            item = item_by_code.get(stock["item_code"])
            if item is not None:
                key = (item.id, stock["facility_id"])
                stock_by_item_facility[key] += stock["available_quantity"]
                if stock["quantity"] > 0:
                    inventory_value_by_item_facility[key] += (
                        stock["carrying_value_gbp"] * stock["available_quantity"]
                        / stock["quantity"]
                    )
        inventory_unit_cost_by_item_facility = {
            key: value / stock_by_item_facility[key]
            for key, value in inventory_value_by_item_facility.items()
            if stock_by_item_facility[key] > 0
        }

        item_by_product_type: dict[tuple[int, str], InventoryItem] = {}
        resale_requirements: dict[tuple[int, int, date], list[tuple[Decimal, Decimal]]] = defaultdict(list)
        for item in session.scalars(select(InventoryItem).where(
            InventoryItem.company_id == company.id,
            InventoryItem.source_type == "product",
        )):
            if item.product_id is not None:
                item_by_product_type[(item.product_id, item.category)] = item

        eligible_rows = sorted(
            rows,
            key=lambda row: (
                row["need_date"], row["order"].created_date, row["order"].reference, row["line"].id,
            ),
        )
        production_groups: dict[tuple[int, int, date], list[dict]] = defaultdict(list)
        for row in eligible_rows:
            order = row["order"]
            line = row["line"]
            product, profile, division = product_data[line.product_id]
            net_quantity = ZERO
            finished_quantity = ZERO
            inventory_carrying_value = ZERO
            facility_id = line.facility_id or profile.facility_id
            reasons = list(row["reasons"])
            if row["status"] == "approved" and profile.product_type in {"manufactured", "resale"}:
                if not row["in_horizon"]:
                    reasons.append("not_planned_outside_horizon")
                else:
                    category = "finished_goods" if profile.product_type == "manufactured" else "resale_inventory"
                    item = item_by_product_type.get((product.id, category))
                    if item is None:
                        raise ValueError(f"inventory item is missing for {profile.sku}: {category}")
                    if facility_id is None and profile.product_type == "resale":
                        facility_ids = list(session.scalars(
                            select(Facility.id).where(Facility.company_id == company.id).order_by(Facility.id)
                        ))
                        if not facility_ids:
                            raise ValueError("company has no manufacturing facilities")
                        facility_id = max(
                            facility_ids,
                            key=lambda candidate: (stock_by_item_facility[(item.id, candidate)], -candidate),
                        )
                    if facility_id is None:
                        raise ValueError(f"product facility is missing for {profile.sku}")
                    if profile.facility_id is not None and facility_id != profile.facility_id:
                        raise ValueError(f"order facility differs from manufacturing master for {profile.sku}")
                    available = stock_by_item_facility[(item.id, facility_id)]
                    uncommitted = max(ZERO, row["outstanding"] - committed_by_line.get(line.id, ZERO))
                    finished_quantity = min(uncommitted, available)
                    stock_by_item_facility[(item.id, facility_id)] -= finished_quantity
                    unit_carrying_cost = inventory_unit_cost_by_item_facility.get(
                        (item.id, facility_id), ZERO
                    )
                    if finished_quantity > 0:
                        inventory_carrying_value = _money(
                            unit_carrying_cost * finished_quantity
                        )
                    uncovered = uncommitted - finished_quantity
                    if profile.product_type == "resale":
                        resale_requirements[(product.id, facility_id, _week(row["need_date"]))].append(
                            (row["outstanding"], finished_quantity)
                        )
                        if uncovered > 0:
                            reasons.append("resale_replenishment_not_releasable")
                    if profile.product_type == "manufactured":
                        net_quantity = uncovered
                    if profile.product_type == "manufactured" and net_quantity > 0:
                        production_groups[(product.id, facility_id, _week(row["need_date"]))].append({
                            **row, "net_quantity": net_quantity, "need_week": _week(row["need_date"]),
                        })
            if row["status"] != "approved":
                reasons.append(f"credit_{row['status']}")
            unit_cost = row["standard_cost_gbp"]
            standard_cost = (
                None if unit_cost is None
                else _money(unit_cost * row["outstanding"])
            )
            incremental_cost = (
                None if unit_cost is None
                else _money(unit_cost * net_quantity)
            )
            surplus = (
                None if standard_cost is None
                else row["commitment_gbp"] - standard_cost
            )
            unsupported_cost = (
                row["commitment_gbp"]
                if row["credit_status"] == "approved" and standard_cost is None
                else ZERO
            )
            session.add(MRPOrderLine(
                mrp_run_id=mrp_run.id, order_id=order.id, order_line_id=line.id,
                customer_id=order.customer_id, product_id=product.id, facility_id=facility_id,
                need_date=row["need_date"], product_type=profile.product_type,
                eligibility=row["status"], credit_status=row["credit_status"],
                reason_codes_json=_json(sorted(set(reasons))),
                outstanding_quantity=row["outstanding"], finished_goods_quantity=finished_quantity,
                net_production_quantity=net_quantity, commitment_gbp=row["commitment_gbp"],
                supported_standard_cost_gbp=standard_cost,
                indicative_standard_cost_surplus_gbp=surplus,
                existing_inventory_carrying_value_gbp=inventory_carrying_value,
                incremental_planned_standard_cost_gbp=incremental_cost,
                unsupported_cost_exposure_gbp=unsupported_cost,
            ))
        session.flush()

        material_gross: dict[tuple[int, int, date], Decimal] = defaultdict(Decimal)
        material_need_dates: dict[tuple[int, int, date], date] = {}
        material_data: dict[int, Material] = {}
        for (product_id, facility_id, need_week), grouped_lines in sorted(production_groups.items()):
            product, profile, division = product_data[product_id]
            finished_quantity = sum((item["net_quantity"] for item in grouped_lines), ZERO)
            route = product_operations(
                session, manufacturing_snapshot.design_config, manufacturing_snapshot.design_name,
                product, profile, division,
            )
            route_yield = D(1)
            for operation in route:
                route_yield *= D(str(operation.yield_fraction))
            requested_starts = finished_quantity / route_yield
            planned_starts = _ceil_multiple(requested_starts, D(profile.batch_size))
            planned_output = planned_starts * route_yield
            surplus = planned_output - finished_quantity
            need_date = min(item["need_date"] for item in grouped_lines)
            production_start = need_date - timedelta(days=profile.lead_days)
            if production_start < as_of:
                production_start = production_start
            machine_total = ZERO
            labour_total = ZERO
            operation_specs: list[dict] = []
            material_specs: list[tuple[BomLine, Material, Decimal]] = []
            if planned_starts > 0:
                route_yield, operation_specs, material_specs = _manufacturing_inputs(
                    session, product, profile, division, manufacturing_snapshot,
                    planned_starts, planned_output, production_start,
                )
                machine_total = sum((spec["machine"] for spec in operation_specs), ZERO)
                labour_total = sum((spec["labour"] for spec in operation_specs), ZERO)
            production = MRPProductionPlan(
                mrp_run_id=mrp_run.id, product_id=product.id, facility_id=facility_id,
                need_week=need_week, production_start_date=production_start,
                required_finished_quantity=finished_quantity,
                planned_start_quantity=planned_starts, planned_output_quantity=planned_output,
                batch_surplus_quantity=surplus, route_yield=route_yield,
                lead_days=profile.lead_days, machine_hours=machine_total, labour_hours=labour_total,
            )
            session.add(production)
            session.flush()
            for spec in operation_specs:
                session.add(MRPOperationPlan(
                    mrp_run_id=mrp_run.id, production_plan_id=production.id,
                    operation_code=spec["code"], work_centre_id=spec["work_centre_id"],
                    machine_hours=spec["machine"], labour_hours=spec["labour"],
                    outsourced=spec["outsourced"],
                ))
                if spec["outsourced"] and spec["service_units"] > 0:
                    session.add(MRPServicePlan(
                        mrp_run_id=mrp_run.id, product_id=product.id, facility_id=facility_id,
                        operation_code=spec["code"], need_week=need_week,
                        required_units=spec["service_units"],
                    ))
            for bom_line, material, quantity in material_specs:
                expected_category = (
                    "raw_materials"
                    if material.category in {"Steel", "Aluminium", "Castings"}
                    else "purchased_components"
                )
                item = session.scalar(select(InventoryItem).where(
                    InventoryItem.company_id == company.id,
                    InventoryItem.material_id == material.id,
                    InventoryItem.category == expected_category,
                ).order_by(InventoryItem.category).limit(1))
                if item is None or bom_line.unit != item.unit:
                    raise ValueError(f"material inventory item or unit is invalid for {material.code}")
                bucket = max(_week(production_start), _week(as_of))
                material_gross[(item.id, facility_id, bucket)] += quantity
                need_key = (item.id, facility_id, bucket)
                material_need_dates[need_key] = min(
                    material_need_dates.get(need_key, production_start), production_start
                )
                material_data[item.id] = material

        for (product_id, facility_id, need_week), quantities in sorted(resale_requirements.items()):
            item = item_by_product_type[(product_id, "resale_inventory")]
            gross = sum((quantity for quantity, _ in quantities), ZERO)
            available = sum((quantity for _, quantity in quantities), ZERO)
            shortage = max(ZERO, gross - available)
            session.add(MRPResalePlan(
                mrp_run_id=mrp_run.id, product_id=product_id,
                inventory_item_id=item.id, facility_id=facility_id, need_week=need_week,
                gross_requirement=gross, available_quantity=available,
                shortage_quantity=shortage,
                reason="resale stock shortage is visible but procurement release is not supported",
            ))
        for item_id, facility_id, bucket in sorted(set(material_gross) | set(incoming)):
            item = session.get(InventoryItem, item_id)
            material = material_data.get(item_id)
            if material is None:
                material = session.get(Material, item.material_id)
            gross = material_gross.get((item_id, facility_id, bucket), ZERO)
            receipts = incoming.get((item_id, facility_id, bucket), ZERO)
            # Inventory snapshots already exclude reservations and quarantine.
            projected_before = stock_by_item_facility.get((item_id, facility_id), ZERO)
            available_before = projected_before
            if material is None:
                raise ValueError(f"material master is missing for inventory item {item.item_code}")
            multiplier, minimum, increment = _item_policies(config, material)
            safety = material.safety_stock * multiplier
            supply = available_before + receipts
            shortage = max(ZERO, gross + safety - supply)
            proposed = ZERO
            if shortage > 0:
                proposed = max(minimum, _ceil_multiple(shortage, increment))
            excess = max(ZERO, proposed - shortage)
            need_date = material_need_dates.get(
                (item_id, facility_id, bucket), bucket + timedelta(days=6)
            )
            planned_release = need_date - timedelta(days=material.lead_days)
            reasons = []
            if planned_release < as_of:
                reasons.append("release_date_in_past")
            if shortage > 0 and proposed == 0:
                reasons.append("unplanned_shortage")
            if receipts > 0:
                reasons.append("dated_procurement_supply")
            if planned_release + timedelta(days=material.lead_days) > bucket + timedelta(days=6):
                reasons.append("lead_time_exceeds_bucket")
            priority = "critical" if material.category in {"Steel", "Aluminium", "Castings"} else "normal"
            session.add(MRPMaterialPlan(
                mrp_run_id=mrp_run.id, inventory_item_id=item.id, material_id=material.id,
                facility_id=facility_id, need_week=bucket,
                need_date=bucket + timedelta(days=6), planned_release_date=planned_release,
                unit=item.unit, gross_requirement=gross, available_before=available_before,
                incoming_quantity=receipts, safety_stock_target=safety,
                projected_shortage=shortage, proposed_quantity=proposed,
                lot_size_excess=excess, lead_days=material.lead_days,
                priority=priority, reason_codes_json=_json(reasons),
            ))
            stock_by_item_facility[(item_id, facility_id)] = max(
                ZERO, available_before + receipts + proposed - gross
            )
        session.flush()
        return _summary_for_run(session, mrp_run, replay=False)


def _summary_for_run(session: Session, run: MRPRun, replay: bool = False) -> dict[str, object]:
    order_lines = session.scalars(select(MRPOrderLine).where(MRPOrderLine.mrp_run_id == run.id)).all()
    materials = session.scalars(select(MRPMaterialPlan).where(MRPMaterialPlan.mrp_run_id == run.id)).all()
    production = session.scalars(select(MRPProductionPlan).where(MRPProductionPlan.mrp_run_id == run.id)).all()
    category: dict[str, dict[str, Decimal | int]] = {
        key: {"count": 0, "value_gbp": ZERO} for key in ("approved", "held", "rejected", "pending")
    }
    for line in order_lines:
        row = category[line.credit_status]
        row["count"] += 1
        row["value_gbp"] += line.commitment_gbp
    approved = category["approved"]["value_gbp"]
    top_customers: dict[int, Decimal] = defaultdict(Decimal)
    for line in order_lines:
        if line.credit_status == "approved":
            top_customers[line.customer_id] += line.commitment_gbp
    shortage_by_unit: dict[str, Decimal] = defaultdict(Decimal)
    proposals_by_unit: dict[str, Decimal] = defaultdict(Decimal)
    for plan in materials:
        shortage_by_unit[plan.unit] += plan.projected_shortage
        proposals_by_unit[plan.unit] += plan.proposed_quantity
    cost_surplus = sum((
        line.indicative_standard_cost_surplus_gbp
        for line in order_lines
        if line.credit_status == "approved" and line.indicative_standard_cost_surplus_gbp is not None
    ), ZERO)
    supported_order_cost = sum((
        line.supported_standard_cost_gbp or ZERO
        for line in order_lines if line.credit_status == "approved"
    ), ZERO)
    costed_order_value = sum((
        line.commitment_gbp for line in order_lines
        if line.credit_status == "approved" and line.supported_standard_cost_gbp is not None
    ), ZERO)
    allocated_inventory_value = sum((
        line.existing_inventory_carrying_value_gbp or ZERO
        for line in order_lines if line.credit_status == "approved"
    ), ZERO)
    incremental_standard_cost = sum((
        line.incremental_planned_standard_cost_gbp or ZERO
        for line in order_lines if line.credit_status == "approved"
    ), ZERO)
    unsupported_cost = sum((
        line.unsupported_cost_exposure_gbp or ZERO
        for line in order_lines if line.credit_status == "approved"
    ), ZERO)
    total_eligible = sum((int(value["count"]) for value in category.values()), 0)
    total_value = sum((D(value["value_gbp"]) for value in category.values()), ZERO)
    result = {
        "run": run.name,
        "as_of": run.as_of_date.isoformat(),
        "horizon": run.horizon_date.isoformat(),
        "eligible_order_lines": total_eligible,
        "eligible_commitment_gbp": str(_money(total_value)),
        "credit_categories": {
            key: {"count": value["count"], "value_gbp": str(_money(D(value["value_gbp"])))}
            for key, value in category.items()
        },
        "category_reconciled": sum(int(value["count"]) for value in category.values()) == len(order_lines)
        and sum((D(value["value_gbp"]) for value in category.values()), ZERO) == total_value,
        "approved_backlog_gbp": str(_money(D(approved))),
        "approved_order_value_gbp": str(_money(D(approved))),
        "costed_approved_order_value_gbp": str(_money(costed_order_value)),
        "supported_standard_cost_on_ordered_products_gbp": str(_money(supported_order_cost)),
        "existing_inventory_carrying_value_allocated_gbp": str(_money(allocated_inventory_value)),
        "incremental_planned_manufacturing_standard_cost_gbp": str(_money(incremental_standard_cost)),
        "unsupported_cost_exposure_gbp": str(_money(unsupported_cost)),
        "credit_review_required_count": sum(1 for line in order_lines if line.eligibility == "review_required"),
        "indicative_standard_cost_surplus_gbp": str(_money(cost_surplus)),
        "supported_standard_cost_surplus_gbp": str(_money(cost_surplus)),
        "financial_cost_reconciliation": {
            "approved_order_value_gbp": str(_money(D(approved))),
            "order_value_with_supported_standard_cost_gbp": str(_money(costed_order_value)),
            "order_value_without_supported_standard_cost_gbp": str(_money(unsupported_cost)),
            "extended_standard_cost_gbp": str(_money(supported_order_cost)),
            "indicative_standard_cost_surplus_gbp": str(_money(cost_surplus)),
            "indicative_surplus_margin_on_supported_value_percent": str(_money(
                cost_surplus / costed_order_value * D(100)
            )) if costed_order_value else None,
            "existing_inventory_carrying_value_allocated_gbp": str(_money(allocated_inventory_value)),
            "incremental_planned_manufacturing_standard_cost_gbp": str(_money(incremental_standard_cost)),
            "basis_note": (
                "Extended standard cost and its indicative surplus use supported per-unit standard cost "
                "times outstanding approved order quantity. Existing inventory carrying value and "
                "incremental planned manufacturing standard cost are separate planning measures and "
                "must not both be subtracted from the same order value."
            ),
        },
        "production_plan_count": len(production),
        "planned_machine_hours": str(sum((row.machine_hours for row in production), ZERO)),
        "planned_labour_hours": str(sum((row.labour_hours for row in production), ZERO)),
        "material_plan_count": len(materials),
        "projected_material_shortages_by_unit": {
            unit: str(amount) for unit, amount in sorted(shortage_by_unit.items())
        },
        "proposed_purchase_quantities_by_unit": {
            unit: str(amount) for unit, amount in sorted(proposals_by_unit.items())
        },
        "active_customer_count": len(top_customers),
        "top_five_customer_concentration": str(_money(
            sum(sorted(top_customers.values(), reverse=True)[:5], ZERO) / D(approved) * D(100)
        )) if D(approved) else "0.00",
        "input_hash": run.input_hash,
        "idempotent_replay": replay,
    }
    commitment_snapshot = session.scalar(select(MRPCommitmentSnapshot).where(
        MRPCommitmentSnapshot.mrp_run_id == run.id
    ))
    if commitment_snapshot is not None:
        result["production_commitments"] = json.loads(commitment_snapshot.snapshot_json)
    return result


def release_mrp_requisitions(
    session: Session,
    mrp_run_name: str,
    procurement_run_name: str,
    release_date: date,
) -> dict[str, object]:
    """Release material proposals through the existing requisition service."""
    with session.begin():
        run = session.scalar(select(MRPRun).where(MRPRun.name == mrp_run_name))
        if run is None:
            raise ValueError(f"MRP run not found: {mrp_run_name}")
        procurement = session.scalar(select(ProcurementRun).where(
            ProcurementRun.name == procurement_run_name
        ))
        if (procurement is None or procurement.company_id != run.company_id
                or procurement.inventory_run_id != run.inventory_run_id):
            raise ValueError("procurement run must match the MRP company and inventory branch")
        if release_date < run.as_of_date or release_date < procurement.start_date:
            raise ValueError("MRP requisitions cannot be released before the planning or procurement date")
        if procurement.end_date is not None and release_date > procurement.end_date:
            raise ValueError("release date is outside the procurement run")
        proposals = session.scalars(
            select(MRPMaterialPlan)
            .where(MRPMaterialPlan.mrp_run_id == run.id, MRPMaterialPlan.proposed_quantity > 0)
            .order_by(MRPMaterialPlan.planned_release_date, MRPMaterialPlan.priority.desc(),
                      MRPMaterialPlan.inventory_item_id, MRPMaterialPlan.need_week)
        ).all()
        created = 0
        released = 0
        for plan in proposals:
            existing = session.scalar(select(MRPRelease).where(
                MRPRelease.mrp_material_plan_id == plan.id
            ))
            if existing is not None:
                if (existing.mrp_run_id != run.id
                        or existing.released_quantity != plan.proposed_quantity):
                    raise ValueError("existing MRP release does not reconcile to its proposal")
                released += 1
                continue
            item = session.get(InventoryItem, plan.inventory_item_id)
            request_date = release_date
            required_date = max(plan.need_date, request_date)
            if procurement.end_date is not None and required_date > procurement.end_date:
                raise ValueError(f"requisition required date exceeds procurement run: {item.item_code}")
            reference = f"MRP-{run.id:04d}-{plan.id:06d}"
            requisition_id = create_requisition_in_transaction(
                session, procurement_run_name, reference, request_date, required_date,
                plan.facility_id, item.item_code, plan.proposed_quantity, plan.priority,
                f"MRP {run.name}; need week {plan.need_week.isoformat()}",
                originating_reference=f"MRP:{run.name}:{plan.id}",
            )
            session.add(MRPRelease(
                mrp_run_id=run.id, mrp_material_plan_id=plan.id,
                requisition_id=requisition_id, release_date=release_date,
                released_quantity=plan.proposed_quantity,
                reason="material shortage released through procurement requisition service",
            ))
            session.flush()
            created += 1
            released += 1
        run.status = "released" if released else run.status
        result = {
            "mrp_run": mrp_run_name, "procurement_run": procurement_run_name,
            "released_requisitions": released, "created_requisitions": created,
            "idempotent_replay": created == 0,
        }
    return result
