"""Lock execution branches before changing their dated commercial inputs."""

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.execution.models import ExecutionPlanRevision, ManufacturingExecutionRun


def lock_execution_branches_for_commercial_change(
    session: Session,
    sales_order_run_id: int,
    effective_date: date,
) -> None:
    runs = session.scalars(select(ManufacturingExecutionRun).where(
        ManufacturingExecutionRun.sales_order_run_id == sales_order_run_id,
    ).order_by(ManufacturingExecutionRun.id).with_for_update()).all()
    for run in runs:
        latest = session.scalar(select(ExecutionPlanRevision).where(
            ExecutionPlanRevision.execution_run_id == run.id,
        ).order_by(ExecutionPlanRevision.revision_number.desc()).limit(1))
        if latest is not None and effective_date <= latest.effective_date:
            raise ValueError(
                "commercial changes must be dated after the latest execution plan revision"
            )
