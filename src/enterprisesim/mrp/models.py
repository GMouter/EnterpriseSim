"""Immutable, run-scoped MRP snapshots and pegged planning requirements."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class MRPRun(Base):
    __tablename__ = "mrp_runs"
    __table_args__ = (
        CheckConstraint("horizon_date >= as_of_date", name="ck_mrp_run_dates"),
        CheckConstraint("status IN ('planned','released')", name="ck_mrp_run_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    order_run_id: Mapped[int] = mapped_column(ForeignKey("sales_order_runs.id"))
    credit_run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    inventory_run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    procurement_run_id: Mapped[int | None] = mapped_column(ForeignKey("procurement_runs.id"), nullable=True)
    manufacturing_revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"))
    as_of_date: Mapped[date] = mapped_column(Date)
    horizon_date: Mapped[date] = mapped_column(Date)
    config_version: Mapped[str] = mapped_column(String(40))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="planned")


class MRPCommitmentSnapshot(Base):
    __tablename__ = "mrp_commitment_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"), unique=True)
    execution_run_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_execution_runs.id"))
    snapshot_json: Mapped[str] = mapped_column(Text)


class MRPOrderLine(Base):
    __tablename__ = "mrp_order_lines"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "order_line_id"),
        CheckConstraint(
            "outstanding_quantity >= 0 AND finished_goods_quantity >= 0 "
            "AND net_production_quantity >= 0 AND commitment_gbp >= 0",
            name="ck_mrp_order_line_quantities",
        ),
        CheckConstraint(
            "eligibility IN ('approved','held','rejected','pending','review_required')",
            name="ck_mrp_order_line_eligibility",
        ),
        CheckConstraint(
            "credit_status IN ('approved','held','rejected','pending')",
            name="ck_mrp_order_line_credit_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_lines.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int | None] = mapped_column(ForeignKey("facilities.id"), nullable=True)
    need_date: Mapped[date] = mapped_column(Date)
    product_type: Mapped[str] = mapped_column(String(20))
    eligibility: Mapped[str] = mapped_column(String(20))
    credit_status: Mapped[str] = mapped_column(String(20))
    reason_codes_json: Mapped[str] = mapped_column(Text)
    outstanding_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    finished_goods_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    net_production_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    commitment_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    supported_standard_cost_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    indicative_standard_cost_surplus_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    existing_inventory_carrying_value_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    incremental_planned_standard_cost_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    unsupported_cost_exposure_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)


class MRPProductionPlan(Base):
    __tablename__ = "mrp_production_plans"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "product_id", "facility_id", "need_week"),
        CheckConstraint(
            "required_finished_quantity > 0 AND planned_start_quantity > 0 "
            "AND planned_output_quantity >= required_finished_quantity AND "
            "batch_surplus_quantity >= 0 AND route_yield > 0 AND route_yield <= 1",
            name="ck_mrp_production_quantities",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    need_week: Mapped[date] = mapped_column(Date)
    production_start_date: Mapped[date] = mapped_column(Date)
    required_finished_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    planned_start_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    planned_output_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    batch_surplus_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    route_yield: Mapped[Decimal] = mapped_column(Numeric(12, 8))
    lead_days: Mapped[int] = mapped_column(Integer)
    machine_hours: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    labour_hours: Mapped[Decimal] = mapped_column(Numeric(24, 6))


class MRPOperationPlan(Base):
    __tablename__ = "mrp_operation_plans"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "production_plan_id", "operation_code"),
        CheckConstraint("machine_hours >= 0 AND labour_hours >= 0", name="ck_mrp_operation_hours"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    production_plan_id: Mapped[int] = mapped_column(ForeignKey("mrp_production_plans.id"))
    operation_code: Mapped[str] = mapped_column(String(40))
    work_centre_id: Mapped[int | None] = mapped_column(ForeignKey("work_centres.id"), nullable=True)
    machine_hours: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    labour_hours: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    outsourced: Mapped[bool] = mapped_column(Boolean, default=False)


class MRPMaterialPlan(Base):
    __tablename__ = "mrp_material_plans"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "inventory_item_id", "facility_id", "need_week"),
        CheckConstraint(
            "gross_requirement >= 0 AND available_before >= 0 AND incoming_quantity >= 0 "
            "AND safety_stock_target >= 0 AND projected_shortage >= 0 "
            "AND proposed_quantity >= 0 AND lot_size_excess >= 0",
            name="ck_mrp_material_quantities",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    need_week: Mapped[date] = mapped_column(Date)
    need_date: Mapped[date] = mapped_column(Date)
    planned_release_date: Mapped[date] = mapped_column(Date)
    unit: Mapped[str] = mapped_column(String(20))
    gross_requirement: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    available_before: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    incoming_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    safety_stock_target: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    projected_shortage: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    proposed_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    lot_size_excess: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    lead_days: Mapped[int] = mapped_column(Integer)
    priority: Mapped[str] = mapped_column(String(20))
    reason_codes_json: Mapped[str] = mapped_column(Text)


class MRPServicePlan(Base):
    __tablename__ = "mrp_service_plans"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "product_id", "facility_id", "operation_code", "need_week"),
        CheckConstraint("required_units >= 0", name="ck_mrp_service_units"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    operation_code: Mapped[str] = mapped_column(String(40))
    need_week: Mapped[date] = mapped_column(Date)
    required_units: Mapped[Decimal] = mapped_column(Numeric(24, 6))


class MRPResalePlan(Base):
    __tablename__ = "mrp_resale_plans"
    __table_args__ = (
        UniqueConstraint("mrp_run_id", "product_id", "facility_id", "need_week"),
        CheckConstraint(
            "gross_requirement >= 0 AND available_quantity >= 0 AND shortage_quantity >= 0",
            name="ck_mrp_resale_quantities",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    need_week: Mapped[date] = mapped_column(Date)
    gross_requirement: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    available_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    shortage_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    reason: Mapped[str] = mapped_column(String(160))


class MRPRelease(Base):
    __tablename__ = "mrp_releases"
    __table_args__ = (
        UniqueConstraint("mrp_material_plan_id"),
        UniqueConstraint("mrp_run_id", "requisition_id"),
        CheckConstraint("released_quantity > 0", name="ck_mrp_release_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mrp_run_id: Mapped[int] = mapped_column(ForeignKey("mrp_runs.id"))
    mrp_material_plan_id: Mapped[int] = mapped_column(ForeignKey("mrp_material_plans.id"))
    requisition_id: Mapped[int] = mapped_column(ForeignKey("purchase_requisitions.id"))
    release_date: Mapped[date] = mapped_column(Date)
    released_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    reason: Mapped[str] = mapped_column(String(300))
