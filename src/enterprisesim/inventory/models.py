"""Inventory masters, dated run balances, movement history and legacy WIP."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Integer, Numeric, String, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class InventoryItem(Base):
    __tablename__ = "inventory_items"
    __table_args__ = (
        UniqueConstraint("company_id", "item_code"),
        UniqueConstraint("company_id", "material_id", "category"),
        UniqueConstraint("company_id", "product_id", "category"),
        CheckConstraint(
            "category IN ('raw_materials','purchased_components','work_in_progress',"
            "'finished_goods','resale_inventory')",
            name="ck_inventory_item_category",
        ),
        CheckConstraint("source_type IN ('material','product')", name="ck_inventory_source_type"),
        CheckConstraint(
            "(source_type = 'material' AND material_id IS NOT NULL AND product_id IS NULL) OR "
            "(source_type = 'product' AND product_id IS NOT NULL AND material_id IS NULL)",
            name="ck_inventory_item_source",
        ),
        CheckConstraint(
            "(countable = 1 AND quantity_scale = 0) OR "
            "(countable = 0 AND quantity_scale BETWEEN 1 AND 6)",
            name="ck_inventory_item_quantity_precision",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    item_code: Mapped[str] = mapped_column(String(60))
    source_type: Mapped[str] = mapped_column(String(20))
    material_id: Mapped[int | None] = mapped_column(ForeignKey("materials.id"))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"))
    category: Mapped[str] = mapped_column(String(30))
    unit: Mapped[str] = mapped_column(String(20))
    countable: Mapped[bool] = mapped_column(Boolean)
    quantity_scale: Mapped[int] = mapped_column(Integer)
    control_account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))


class InventoryWarehouse(Base):
    __tablename__ = "inventory_warehouses"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    code: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(100))


class InventoryLocation(Base):
    __tablename__ = "inventory_locations"
    __table_args__ = (
        UniqueConstraint("warehouse_id", "code"),
        CheckConstraint(
            "location_type IN ('material_storage','component_storage','production_staging',"
            "'work_in_progress','finished_goods','quality_quarantine','dispatch_staging')",
            name="ck_inventory_location_type",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("inventory_warehouses.id"))
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(100))
    location_type: Mapped[str] = mapped_column(String(30))


class InventoryRun(Base):
    __tablename__ = "inventory_runs"
    __table_args__ = (
        UniqueConstraint("company_id", "run_key"),
        CheckConstraint("run_type IN ('opening','operational','demonstration')", name="ck_inventory_run_type"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_inventory_run_dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    run_key: Mapped[str] = mapped_column(String(100))
    run_type: Mapped[str] = mapped_column(String(20))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64))


class InventoryBalance(Base):
    """Run/item/facility weighted-average valuation pool."""

    __tablename__ = "inventory_balances"
    __table_args__ = (
        UniqueConstraint("run_id", "item_id", "facility_id"),
        CheckConstraint("quantity >= 0 AND carrying_value >= 0", name="ck_inventory_balance_nonnegative"),
        CheckConstraint("quantity <> 0 OR carrying_value = 0", name="ck_inventory_balance_zero_value"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=Decimal(0))
    carrying_value: Mapped[Decimal] = mapped_column(MoneyType(), default=Decimal(0))


class InventoryLocationBalance(Base):
    __tablename__ = "inventory_location_balances"
    __table_args__ = (
        UniqueConstraint("balance_id", "location_id"),
        CheckConstraint("quantity >= 0", name="ck_inventory_location_balance_nonnegative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    balance_id: Mapped[int] = mapped_column(ForeignKey("inventory_balances.id"))
    location_id: Mapped[int] = mapped_column(ForeignKey("inventory_locations.id"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=Decimal(0))


class InventoryMovement(Base):
    __tablename__ = "inventory_movements"
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key"),
        CheckConstraint(
            "movement_type IN ('opening','receipt','issue','transfer','adjustment',"
            "'quarantine','release')",
            name="ck_inventory_movement_type",
        ),
        CheckConstraint("quantity > 0 AND carrying_value >= 0", name="ck_inventory_movement_amounts"),
        CheckConstraint(
            "movement_type IN ('transfer','quarantine','release') OR quantity_delta <> 0",
            name="ck_inventory_movement_quantity_delta",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    movement_type: Mapped[str] = mapped_column(String(20))
    effective_date: Mapped[date] = mapped_column(Date)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    quantity_delta: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    carrying_value: Mapped[Decimal] = mapped_column(MoneyType())
    value_delta: Mapped[Decimal] = mapped_column(MoneyType())
    valuation_adjustment_gbp: Mapped[Decimal] = mapped_column(MoneyType(), default=Decimal(0))
    unit_carrying_cost: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_locations.id"))
    to_location_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_locations.id"))
    lot_code: Mapped[str | None] = mapped_column(String(100))
    lot_date: Mapped[date | None] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(200))
    provenance: Mapped[str] = mapped_column(String(100))


class WipBatch(Base):
    __tablename__ = "inventory_wip_batches"
    __table_args__ = (
        UniqueConstraint("run_id", "batch_code"),
        CheckConstraint("planned_quantity > 0", name="ck_inventory_wip_quantity"),
        CheckConstraint(
            "material_cost >= 0 AND labour_cost >= 0 AND other_conversion_cost >= 0 "
            "AND unallocated_legacy_cost >= 0 AND carrying_value > 0",
            name="ck_inventory_wip_costs_nonnegative",
        ),
        CheckConstraint(
            "material_cost + labour_cost + other_conversion_cost + unallocated_legacy_cost = carrying_value",
            name="ck_inventory_wip_cost_reconciliation",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    batch_code: Mapped[str] = mapped_column(String(100))
    planned_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    current_stage: Mapped[str] = mapped_column(String(100))
    material_cost: Mapped[Decimal] = mapped_column(MoneyType())
    labour_cost: Mapped[Decimal] = mapped_column(MoneyType())
    other_conversion_cost: Mapped[Decimal] = mapped_column(MoneyType())
    unallocated_legacy_cost: Mapped[Decimal] = mapped_column(MoneyType())
    carrying_value: Mapped[Decimal] = mapped_column(MoneyType())
    production_date: Mapped[date] = mapped_column(Date)
    provenance: Mapped[str] = mapped_column(String(100))
    configuration_fingerprint: Mapped[str] = mapped_column(String(64))


class InventoryReservation(Base):
    __tablename__ = "inventory_reservations"
    __table_args__ = (UniqueConstraint("run_id", "reservation_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    location_id: Mapped[int] = mapped_column(ForeignKey("inventory_locations.id"))
    reservation_key: Mapped[str] = mapped_column(String(120))
    source_reference: Mapped[str] = mapped_column(String(120))
    created_date: Mapped[date] = mapped_column(Date)


class InventoryReservationEvent(Base):
    __tablename__ = "inventory_reservation_events"
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key"),
        CheckConstraint("action IN ('reserve','release')", name="ck_inventory_reservation_action"),
        CheckConstraint("quantity > 0", name="ck_inventory_reservation_event_quantity"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"))
    reservation_id: Mapped[int] = mapped_column(ForeignKey("inventory_reservations.id"))
    action: Mapped[str] = mapped_column(String(10))
    effective_date: Mapped[date] = mapped_column(Date)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    reason: Mapped[str] = mapped_column(String(200))


@event.listens_for(InventoryMovement, "before_update")
@event.listens_for(InventoryMovement, "before_delete")
@event.listens_for(InventoryReservationEvent, "before_update")
@event.listens_for(InventoryReservationEvent, "before_delete")
def prevent_inventory_event_mutation(mapper, connection, target):
    raise ValueError("inventory movement and reservation history is immutable")
