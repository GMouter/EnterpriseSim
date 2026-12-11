"""Run-isolated production orders, material requirements and release history."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class ManufacturingExecutionRun(Base):
    __tablename__ = "manufacturing_execution_runs"
    __table_args__ = (
        CheckConstraint("horizon_date >= as_of_date", name="ck_execution_run_dates"),
        CheckConstraint("release_window_days BETWEEN 0 AND 90", name="ck_execution_release_window"),
        CheckConstraint(
            "release_policy IN ('earliest_planned_start','earliest_customer_due_date','commercial_priority')",
            name="ck_execution_release_policy",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    company_simulation_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    scheduling_run_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_runs.id"))
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    inventory_run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"), unique=True)
    procurement_run_id: Mapped[int | None] = mapped_column(ForeignKey("procurement_runs.id"))
    sales_order_run_id: Mapped[int] = mapped_column(ForeignKey("sales_order_runs.id"))
    credit_run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    manufacturing_revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"))
    as_of_date: Mapped[date] = mapped_column(Date)
    horizon_date: Mapped[date] = mapped_column(Date)
    release_policy: Mapped[str] = mapped_column(String(40))
    release_window_days: Mapped[int] = mapped_column(Integer)
    config_version: Mapped[str] = mapped_column(String(40))
    config_json: Mapped[str] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64))
    inventory_baseline_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="planned")


class ExecutionPlanRevision(Base):
    __tablename__ = "execution_plan_revisions"
    __table_args__ = (
        UniqueConstraint("execution_run_id", "revision_number", name="uq_execution_plan_revision_number"),
        CheckConstraint("revision_number > 0", name="ck_execution_plan_revision_number"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    revision_number: Mapped[int] = mapped_column(Integer)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    scheduling_run_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_runs.id"))
    effective_date: Mapped[date] = mapped_column(Date)
    predecessor_revision_id: Mapped[int | None] = mapped_column(ForeignKey("execution_plan_revisions.id"))
    input_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    creation_source: Mapped[str] = mapped_column(String(30))


class ExecutionPlanRevisionEvent(Base):
    __tablename__ = "execution_plan_revision_events"
    __table_args__ = (
        UniqueConstraint("execution_run_id", "sequence", name="uq_execution_revision_event_sequence"),
        CheckConstraint("sequence > 0", name="ck_execution_revision_event_sequence"),
        CheckConstraint("status IN ('active','superseded')", name="ck_execution_revision_event_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    plan_revision_id: Mapped[int] = mapped_column(ForeignKey("execution_plan_revisions.id"))
    event_date: Mapped[date] = mapped_column(Date)
    sequence: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    reason_code: Mapped[str] = mapped_column(String(100))


class ProductionOrder(Base):
    __tablename__ = "production_orders"
    __table_args__ = (
        UniqueConstraint("execution_run_id", "schedule_batch_id", name="uq_execution_schedule_batch"),
        UniqueConstraint("execution_run_id", "reference", name="uq_execution_order_reference"),
        CheckConstraint(
            "status IN ('awaiting_release','material_blocked','commercially_blocked',"
            "'resource_blocked','released','cancelled')",
            name="ck_production_order_status",
        ),
        CheckConstraint(
            "planned_start_quantity > 0 AND expected_good_output > 0 AND required_good_output >= 0",
            name="ck_production_order_quantities",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    plan_revision_id: Mapped[int | None] = mapped_column(ForeignKey("execution_plan_revisions.id"))
    schedule_batch_id: Mapped[int] = mapped_column(ForeignKey("production_schedule_batches.id"))
    reference: Mapped[str] = mapped_column(String(120))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    manufacturing_revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"))
    planned_start_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    expected_good_output: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    required_good_output: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    planned_start_at: Mapped[datetime] = mapped_column(DateTime)
    planned_completion_at: Mapped[datetime] = mapped_column(DateTime)
    requested_delivery_date: Mapped[date] = mapped_column(Date)
    commercial_priority: Mapped[str] = mapped_column(String(30))
    source_order_references_json: Mapped[str] = mapped_column(Text)
    frozen_bom_json: Mapped[str] = mapped_column(Text)
    frozen_routing_json: Mapped[str] = mapped_column(Text)
    frozen_input_hash: Mapped[str] = mapped_column(String(64))
    created_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="awaiting_release")


class ProductionOrderPegging(Base):
    __tablename__ = "production_order_pegging"
    __table_args__ = (
        UniqueConstraint("production_order_id", "order_line_id", name="uq_production_order_pegging"),
        CheckConstraint("allocated_good_quantity > 0", name="ck_production_order_pegging_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_lines.id"))
    allocated_good_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    requested_delivery_date: Mapped[date] = mapped_column(Date)
    commercial_priority: Mapped[str] = mapped_column(String(30))


class ProductionOrderOperation(Base):
    __tablename__ = "production_order_operations"
    __table_args__ = (
        UniqueConstraint("production_order_id", "sequence", name="uq_production_order_operation"),
        CheckConstraint(
            "sequence > 0 AND setup_hours >= 0 AND machine_hours >= 0 AND labour_hours >= 0 "
            "AND input_quantity > 0 AND output_quantity > 0 AND yield_fraction > 0 "
            "AND yield_fraction <= 1",
            name="ck_production_order_operation_values",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    operation_code: Mapped[str] = mapped_column(String(60))
    work_centre_id: Mapped[int | None] = mapped_column(ForeignKey("work_centres.id"))
    outsourced: Mapped[bool] = mapped_column(Boolean, default=False)
    setup_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    machine_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    labour_hours: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    input_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    output_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    yield_fraction: Mapped[Decimal] = mapped_column(Numeric(12, 8))
    planned_start_at: Mapped[datetime | None] = mapped_column(DateTime)
    planned_completion_at: Mapped[datetime | None] = mapped_column(DateTime)
    external_lead_days: Mapped[int] = mapped_column(Integer, default=0)


class OutsourcedProcessingJob(Base):
    __tablename__ = "outsourced_processing_jobs"
    __table_args__ = (
        UniqueConstraint("operation_id", name="uq_outsourced_job_operation"),
        UniqueConstraint("execution_run_id", "external_reference",
                         name="uq_outsourced_job_external_reference"),
        CheckConstraint(
            "authorized_input_quantity > 0",
            name="ck_outsourced_job_authorized_quantity",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(
        ForeignKey("manufacturing_execution_runs.id"),
    )
    production_order_id: Mapped[int] = mapped_column(
        ForeignKey("production_orders.id"),
    )
    operation_id: Mapped[int] = mapped_column(
        ForeignKey("production_order_operations.id"),
    )
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    purchase_order_line_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_order_lines.id"), nullable=True,
    )
    external_reference: Mapped[str] = mapped_column(String(120))
    authorized_input_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    quantity_unit: Mapped[str] = mapped_column(String(30))
    source: Mapped[str] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(),
    )


class ProductionOperationExecutionEvent(Base):
    __tablename__ = "production_operation_execution_events"
    __table_args__ = (
        UniqueConstraint("operation_id", "sequence",
                         name="uq_operation_execution_event_sequence"),
        UniqueConstraint("execution_run_id", "idempotency_key",
                         name="uq_operation_execution_event_idempotency"),
        Index(
            "ix_operation_execution_run_effective",
            "execution_run_id",
            "effective_at",
        ),
        CheckConstraint("sequence > 0", name="ck_operation_execution_sequence"),
        CheckConstraint(
            "event_type IN ('started','progress','suspended','resumed','completed',"
            "'cancelled','quality_disposition','handoff','supplier_started','returned',"
            "'reversal')",
            name="ck_operation_execution_event_type",
        ),
        CheckConstraint(
            "quantity IS NULL OR quantity >= 0",
            name="ck_operation_execution_quantity",
        ),
        CheckConstraint(
            "accepted_quantity >= 0 AND rejected_quantity >= 0 "
            "AND machine_hours >= 0 AND labour_hours >= 0",
            name="ck_operation_execution_measurements",
        ),
        CheckConstraint(
            "quality_disposition IS NULL OR quality_disposition IN ('accepted','rejected')",
            name="ck_operation_execution_quality_disposition",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(
        ForeignKey("manufacturing_execution_runs.id"),
    )
    production_order_id: Mapped[int] = mapped_column(
        ForeignKey("production_orders.id"),
    )
    operation_id: Mapped[int] = mapped_column(
        ForeignKey("production_order_operations.id"),
    )
    plan_revision_id: Mapped[int] = mapped_column(
        ForeignKey("execution_plan_revisions.id"),
    )
    outsourced_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("outsourced_processing_jobs.id"), nullable=True,
    )
    sequence: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(30))
    effective_at: Mapped[datetime] = mapped_column(DateTime)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(),
    )
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 6))
    quantity_unit: Mapped[str | None] = mapped_column(String(30))
    quality_disposition: Mapped[str | None] = mapped_column(String(20))
    accepted_quantity: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), default=Decimal(0), server_default=text("0"),
    )
    rejected_quantity: Mapped[Decimal] = mapped_column(
        Numeric(24, 6), default=Decimal(0), server_default=text("0"),
    )
    machine_hours: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True,
    )
    labour_hours: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True,
    )
    source: Mapped[str] = mapped_column(String(60))
    source_reference: Mapped[str | None] = mapped_column(String(120))
    idempotency_key: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str] = mapped_column(String(300))
    reverses_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_operation_execution_events.id"), nullable=True,
    )
    detail_json: Mapped[str] = mapped_column(Text)


class ProductionMaterialRequirement(Base):
    __tablename__ = "production_material_requirements"
    __table_args__ = (
        UniqueConstraint("production_order_id", "sequence", name="uq_production_material_requirement"),
        CheckConstraint(
            "requirement_type IN ('raw_material','purchased_component','outsourced_processing',"
            "'non_inventory_service')",
            name="ck_production_material_requirement_type",
        ),
        CheckConstraint(
            "base_quantity >= 0 AND required_quantity >= 0 AND scrap_rate >= 0 "
            "AND scrap_rate < 1",
            name="ck_production_material_requirement_quantity",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    bom_line_id: Mapped[int | None] = mapped_column(ForeignKey("bom_lines.id"))
    operation_id: Mapped[int | None] = mapped_column(ForeignKey("production_order_operations.id"))
    material_id: Mapped[int | None] = mapped_column(ForeignKey("materials.id"))
    inventory_item_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    requirement_type: Mapped[str] = mapped_column(String(30))
    material_code: Mapped[str] = mapped_column(String(40))
    unit: Mapped[str] = mapped_column(String(20))
    base_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    scrap_rate: Mapped[Decimal] = mapped_column(Numeric(12, 8))
    required_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    rounding_method: Mapped[str] = mapped_column(String(40))
    allocation_method: Mapped[str] = mapped_column(String(40), default="batch_staging")


class ProductionMaterialReservation(Base):
    __tablename__ = "production_material_reservations"
    __table_args__ = (
        UniqueConstraint("inventory_reservation_id", name="uq_execution_inventory_reservation"),
        CheckConstraint("reserved_quantity > 0", name="ck_execution_reservation_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    requirement_id: Mapped[int] = mapped_column(ForeignKey("production_material_requirements.id"))
    inventory_reservation_id: Mapped[int] = mapped_column(ForeignKey("inventory_reservations.id"))
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    location_id: Mapped[int] = mapped_column(ForeignKey("inventory_locations.id"))
    reserved_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    reservation_date: Mapped[date] = mapped_column(Date)
    reservation_key: Mapped[str] = mapped_column(String(120), unique=True)


class ProductionMaterialEvent(Base):
    __tablename__ = "production_material_events"
    __table_args__ = (
        UniqueConstraint(
            "issue_event_id", "sequence",
            name="uq_production_material_event_sequence",
        ),
        UniqueConstraint(
            "execution_run_id", "idempotency_key",
            name="uq_production_material_event_idempotency",
        ),
        UniqueConstraint(
            "reverses_event_id",
            name="uq_production_material_event_reversal_target",
        ),
        Index(
            "ix_production_material_order_effective",
            "production_order_id",
            "effective_at",
        ),
        CheckConstraint("sequence > 0", name="ck_production_material_event_sequence"),
        CheckConstraint(
            "event_type IN ('issued','consumed','returned','external_handoff',"
            "'external_return','external_consumed','reversal')",
            name="ck_production_material_event_type",
        ),
        CheckConstraint(
            "quantity > 0 AND carrying_value_gbp >= 0",
            name="ck_production_material_event_amounts",
        ),
        CheckConstraint(
            "disposition IS NULL OR disposition IN "
            "('serviceable','quarantined','accepted','rejected')",
            name="ck_production_material_event_disposition",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(
        ForeignKey("manufacturing_execution_runs.id"),
    )
    production_order_id: Mapped[int] = mapped_column(
        ForeignKey("production_orders.id"),
    )
    requirement_id: Mapped[int] = mapped_column(
        ForeignKey("production_material_requirements.id"),
    )
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    operation_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_order_operations.id"), nullable=True,
    )
    outsourced_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("outsourced_processing_jobs.id"), nullable=True,
    )
    issue_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_material_events.id"), nullable=True,
    )
    inventory_movement_id: Mapped[int | None] = mapped_column(
        ForeignKey("inventory_movements.id"), nullable=True, unique=True,
    )
    inventory_reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("inventory_reservations.id"), nullable=True,
    )
    sequence: Mapped[int] = mapped_column(Integer)
    event_type: Mapped[str] = mapped_column(String(30))
    effective_at: Mapped[datetime] = mapped_column(DateTime)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(),
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    unit: Mapped[str] = mapped_column(String(20))
    carrying_value_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    disposition: Mapped[str | None] = mapped_column(String(20), nullable=True)
    source_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str] = mapped_column(String(300))
    reverses_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("production_material_events.id"), nullable=True,
    )


class ProductionOperationMaterialEvidence(Base):
    __tablename__ = "production_operation_material_evidence"
    __table_args__ = (
        UniqueConstraint(
            "execution_event_id", "material_event_id",
            name="uq_operation_material_evidence_link",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_event_id: Mapped[int] = mapped_column(
        ForeignKey("production_operation_execution_events.id"),
    )
    material_event_id: Mapped[int] = mapped_column(
        ForeignKey("production_material_events.id"),
    )


class ProductionOrderEvent(Base):
    __tablename__ = "production_order_events"
    __table_args__ = (
        UniqueConstraint("production_order_id", "sequence", name="uq_production_order_event_sequence"),
        CheckConstraint(
            "status IN ('awaiting_release','material_blocked','commercially_blocked',"
            "'resource_blocked','released','cancelled')",
            name="ck_production_order_event_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    event_date: Mapped[date] = mapped_column(Date)
    sequence: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30))
    reason_code: Mapped[str] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(40))
    detail_json: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)


class ProductionReleaseAudit(Base):
    __tablename__ = "production_release_audits"
    __table_args__ = (
        UniqueConstraint("production_order_id", "release_date", name="uq_production_release_audit_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    production_order_id: Mapped[int] = mapped_column(ForeignKey("production_orders.id"))
    release_date: Mapped[date] = mapped_column(Date)
    reservation_count: Mapped[int] = mapped_column(Integer)
    physical_quantity_hash_before: Mapped[str] = mapped_column(String(64))
    physical_quantity_hash_after: Mapped[str] = mapped_column(String(64))
    carrying_value_hash_before: Mapped[str] = mapped_column(String(64))
    carrying_value_hash_after: Mapped[str] = mapped_column(String(64))
    inventory_movement_max_id_before: Mapped[int] = mapped_column(Integer, default=0)
    inventory_movement_max_id_after: Mapped[int] = mapped_column(Integer, default=0)


@event.listens_for(ProductionOrderEvent, "before_update")
@event.listens_for(ProductionOrderEvent, "before_delete")
@event.listens_for(ProductionOperationExecutionEvent, "before_update")
@event.listens_for(ProductionOperationExecutionEvent, "before_delete")
@event.listens_for(ProductionMaterialEvent, "before_update")
@event.listens_for(ProductionMaterialEvent, "before_delete")
@event.listens_for(ProductionOperationMaterialEvidence, "before_update")
@event.listens_for(ProductionOperationMaterialEvidence, "before_delete")
@event.listens_for(OutsourcedProcessingJob, "before_update")
@event.listens_for(OutsourcedProcessingJob, "before_delete")
@event.listens_for(ExecutionPlanRevisionEvent, "before_update")
@event.listens_for(ExecutionPlanRevisionEvent, "before_delete")
@event.listens_for(ProductionReleaseAudit, "before_update")
@event.listens_for(ProductionReleaseAudit, "before_delete")
@event.listens_for(ExecutionPlanRevision, "before_update")
@event.listens_for(ExecutionPlanRevision, "before_delete")
def prevent_execution_history_mutation(mapper, connection, target):
    raise ValueError("production execution history is immutable")
