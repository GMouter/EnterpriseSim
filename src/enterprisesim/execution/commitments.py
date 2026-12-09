"""Read-only, dated production commitment projections."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.order_models import SalesOrder, SalesOrderCancellation, SalesOrderLine
from enterprisesim.execution.models import (
    ManufacturingExecutionRun, ProductionOrder, ProductionOrderEvent, ProductionOrderPegging,
)


def production_commitments(
    session: Session, execution_run_name: str, as_of: date,
) -> dict[str, object]:
    """Project released pegging and excess demand for one inventory branch."""
    run = session.scalar(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.name == execution_run_name
    ))
    if run is None:
        raise ValueError(f"manufacturing execution run not found: {execution_run_name}")
    if as_of < run.as_of_date:
        raise ValueError("commitment date precedes the execution run")
    orders = session.scalars(select(ProductionOrder).where(
        ProductionOrder.execution_run_id == run.id, ProductionOrder.created_date <= as_of,
    )).all()
    ids = [order.id for order in orders]
    latest: dict[int, str] = {}
    if ids:
        events = session.scalars(select(ProductionOrderEvent).where(
            ProductionOrderEvent.production_order_id.in_(ids),
            ProductionOrderEvent.event_date <= as_of,
        ).order_by(ProductionOrderEvent.event_date, ProductionOrderEvent.sequence,
                   ProductionOrderEvent.id)).all()
        for event in events:
            latest[event.production_order_id] = event.status
    released = [order_id for order_id in ids if latest.get(order_id) == "released"]
    quantities: dict[int, Decimal] = defaultdict(Decimal)
    if released:
        for link in session.scalars(select(ProductionOrderPegging).where(
            ProductionOrderPegging.production_order_id.in_(released)
        )):
            line = session.get(SalesOrderLine, link.order_line_id)
            order = session.get(SalesOrder, link.order_id)
            if (line is None or order is None or line.order_id != order.id
                    or order.run_id != run.sales_order_run_id):
                raise ValueError(f"invalid commercial pegging for production order {link.production_order_id}")
            quantities[link.order_line_id] += link.allocated_good_quantity
    cancellations: dict[int, int] = defaultdict(int)
    if quantities:
        for cancellation in session.scalars(select(SalesOrderCancellation).where(
            SalesOrderCancellation.order_line_id.in_(quantities),
            SalesOrderCancellation.event_date <= as_of,
        )):
            cancellations[cancellation.order_line_id] += cancellation.quantity
    lines = []
    for line_id, quantity in sorted(quantities.items()):
        line = session.get(SalesOrderLine, line_id)
        if line is None:
            raise ValueError(f"committed sales order line missing: {line_id}")
        outstanding = Decimal(line.ordered_quantity - cancellations[line_id])
        if outstanding < 0:
            raise ValueError(f"customer cancellations exceed ordered quantity for line {line_id}")
        lines.append({
            "order_line_id": line_id,
            "ordered_quantity": str(line.ordered_quantity),
            "cancelled_quantity": str(cancellations[line_id]),
            "outstanding_quantity": str(outstanding),
            "released_quantity": str(quantity),
            "eligible_quantity": str(min(quantity, outstanding)),
            "excess_quantity": str(max(Decimal(0), quantity - outstanding)),
        })
    return {
        "execution_run": run.name,
        "execution_run_id": run.id,
        "inventory_run_id": run.inventory_run_id,
        "as_of": as_of.isoformat(),
        "lines": lines,
    }
