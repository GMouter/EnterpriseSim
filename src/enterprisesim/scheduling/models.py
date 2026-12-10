"""Immutable production schedules, calendar periods and batch demand links."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base


class SchedulingRun(Base):
    __tablename__ = "production_schedule_runs"
    __table_args__ = (
        CheckConstraint("horizon_date >= as_of_date", name="ck_schedule_run_dates"),
        CheckConstraint(
            "policy IN ('earliest_due_date','commercial_priority','bottleneck_aware')",
            name="ck_schedule_run_policy",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    execution_run_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "manufacturing_execution_runs.id",
            name="fk_schedule_run_execution_run",
        ),
        nullable=True,
    )
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    company_simulation_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    credit_run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    inventory_run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    procurement_run_id: Mapped[int | None] = mapped_column(ForeignKey("procurement_runs.id"), nullable=True)
    manufacturing_revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"))
    as_of_date: Mapped[date] = mapped_column(Date)
    horizon_date: Mapped[date] = mapped_column(Date)
    policy: Mapped[str] = mapped_column(String(40))
    config_version: Mapped[str] = mapped_column(String(40))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    capacity_snapshot_as_of: Mapped[date | None] = mapped_column(Date, nullable=True)
    capacity_snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    capacity_snapshot_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="scheduled")


class ScheduleBatch(Base):
    __tablename__ = "production_schedule_batches"
    __table_args__ = (
        UniqueConstraint("schedule_run_id", "mrp_production_plan_id", "batch_sequence"),
        CheckConstraint(
            "batch_sequence > 0 AND batch_size > 0 AND planned_start_quantity > 0 "
            "AND required_good_output >= 0 AND planned_good_output > 0",
            name="ck_schedule_batch_quantities",
        ),
        CheckConstraint(
            "material_status IN ('ready','conditional','blocked') "
            "AND schedule_status IN ('scheduled','unscheduled')",
            name="ck_schedule_batch_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_run_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_runs.id"))
    mrp_production_plan_id: Mapped[int] = mapped_column(ForeignKey("mrp_production_plans.id"))
    batch_sequence: Mapped[int] = mapped_column(Integer)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    batch_size: Mapped[int] = mapped_column(Integer)
    planned_start_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    required_good_output: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    planned_good_output: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    source_order_line_ids_json: Mapped[str] = mapped_column(Text)
    source_order_references_json: Mapped[str] = mapped_column(Text)
    requested_delivery_date: Mapped[date] = mapped_column(Date)
    completion_target_date: Mapped[date] = mapped_column(Date)
    commercial_priority: Mapped[str] = mapped_column(String(30))
    material_status: Mapped[str] = mapped_column(String(20))
    material_ready_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    schedule_status: Mapped[str] = mapped_column(String(20))
    unscheduled_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    scheduled_start_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scheduled_completion_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ScheduleBatchOrderLine(Base):
    __tablename__ = "production_schedule_batch_orders"
    __table_args__ = (
        UniqueConstraint("schedule_batch_id", "order_line_id"),
        CheckConstraint("allocated_good_quantity > 0", name="ck_schedule_batch_order_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_batch_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_batches.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_lines.id"))
    allocated_good_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    requested_delivery_date: Mapped[date] = mapped_column(Date)
    commercial_priority: Mapped[str] = mapped_column(String(30))


class ScheduleOperation(Base):
    __tablename__ = "production_schedule_operations"
    __table_args__ = (
        UniqueConstraint("schedule_batch_id", "sequence"),
        CheckConstraint(
            "sequence > 0 AND setup_hours >= 0 AND machine_hours >= 0 AND labour_hours >= 0 "
            "AND input_quantity > 0 AND output_quantity > 0 AND yield_fraction > 0 "
            "AND yield_fraction <= 1",
            name="ck_schedule_operation_values",
        ),
        CheckConstraint(
            "schedule_status IN ('scheduled','unscheduled')",
            name="ck_schedule_operation_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_run_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_runs.id"))
    schedule_batch_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_batches.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    operation_code: Mapped[str] = mapped_column(String(60))
    work_centre_id: Mapped[int | None] = mapped_column(ForeignKey("work_centres.id"), nullable=True)
    outsourced: Mapped[bool] = mapped_column(Boolean, default=False)
    setup_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    machine_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    labour_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    input_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    output_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    yield_fraction: Mapped[Decimal] = mapped_column(Numeric(12, 8))
    predecessor_operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_schedule_operations.id"), nullable=True
    )
    external_lead_days: Mapped[int] = mapped_column(Integer, default=0)
    schedule_status: Mapped[str] = mapped_column(String(20))
    unscheduled_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    start_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    end_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ScheduleOperationSegment(Base):
    __tablename__ = "production_schedule_segments"
    __table_args__ = (
        UniqueConstraint("operation_id", "sequence"),
        CheckConstraint("sequence > 0 AND machine_load_hours >= 0 AND labour_load_hours >= 0",
                       name="ck_schedule_segment_loads"),
        CheckConstraint("segment_type IN ('setup','processing','outsourced')",
                       name="ck_schedule_segment_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_operations.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    segment_type: Mapped[str] = mapped_column(String(20))
    start_at: Mapped[datetime] = mapped_column(DateTime)
    end_at: Mapped[datetime] = mapped_column(DateTime)
    machine_load_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    labour_load_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))


class ScheduleCapacityPeriod(Base):
    __tablename__ = "production_schedule_capacity_periods"
    __table_args__ = (
        UniqueConstraint("schedule_run_id", "resource_type", "facility_id", "work_centre_id",
                         "period_start"),
        CheckConstraint("resource_type IN ('machine','labour')", name="ck_schedule_resource_type"),
        CheckConstraint(
            "period_end > period_start AND theoretical_capacity_hours >= 0 "
            "AND maintenance_hours >= 0 AND downtime_hours >= 0 "
            "AND scheduled_capacity_hours >= 0 AND practical_capacity_hours >= 0 "
            "AND allocated_hours >= 0 AND committed_hours >= 0",
            name="ck_schedule_capacity_values",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_run_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_runs.id"))
    resource_type: Mapped[str] = mapped_column(String(20))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    work_centre_id: Mapped[int | None] = mapped_column(ForeignKey("work_centres.id"), nullable=True)
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)
    theoretical_capacity_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    maintenance_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    downtime_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    scheduled_capacity_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    practical_capacity_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    allocated_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal(0))
    committed_hours: Mapped[Decimal] = mapped_column(
        Numeric(18, 6), default=Decimal(0), server_default=text("0"),
    )
    downtime_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
