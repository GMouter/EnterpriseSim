"""Run-scoped purchasing profiles, requisitions, orders and receipt history."""

from datetime import date
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class SupplierCommercialProfile(Base):
    __tablename__ = "supplier_commercial_profiles"
    __table_args__ = (
        UniqueConstraint("supplier_id", "material_id", "version"),
        UniqueConstraint("supplier_id", "service_code", "version"),
        CheckConstraint(
            "(supply_type = 'material' AND material_id IS NOT NULL AND service_code IS NULL) OR "
            "(supply_type = 'outsourced_processing' AND material_id IS NULL AND service_code IS NOT NULL)",
            name="ck_supplier_profile_supply_type",
        ),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_supplier_profile_dates"),
        CheckConstraint("version > 0", name="ck_supplier_profile_version"),
        CheckConstraint(
            "reference_price_gbp > 0 AND price_sensitivity >= 0 AND energy_exposure >= 0 "
            "AND freight_index_sensitivity >= 0 AND minimum_quantity > 0 AND quantity_increment > 0 "
            "AND capacity_quantity > 0 AND capacity_period_days > 0 AND lead_days >= 0 "
            "AND lead_variability_days >= 0 AND delivery_reliability >= 0 AND delivery_reliability <= 1 "
            "AND quality_acceptance >= 0 AND quality_acceptance <= 1 AND payment_days >= 0 "
            "AND freight_gbp_per_unit >= 0",
            name="ck_supplier_profile_values",
        ),
        CheckConstraint("risk_classification IN ('low','medium','high')", name="ck_supplier_profile_risk"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    material_id: Mapped[int | None] = mapped_column(ForeignKey("materials.id"))
    service_code: Mapped[str | None] = mapped_column(String(60))
    supply_type: Mapped[str] = mapped_column(String(30))
    version: Mapped[int] = mapped_column(Integer)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    reference_price_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    transaction_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    reference_price_date: Mapped[date] = mapped_column(Date)
    price_sensitivity: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    supplier_adjustment: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    energy_exposure: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    freight_gbp_per_unit: Mapped[Decimal] = mapped_column(MoneyType())
    freight_index_sensitivity: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    minimum_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    quantity_increment: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    capacity_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    capacity_period_days: Mapped[int] = mapped_column(Integer)
    lead_days: Mapped[int] = mapped_column(Integer)
    lead_variability_days: Mapped[int] = mapped_column(Integer)
    delivery_reliability: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    quality_acceptance: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    payment_days: Mapped[int] = mapped_column(Integer)
    geographic_exposure: Mapped[str] = mapped_column(String(40))
    risk_classification: Mapped[str] = mapped_column(String(20))
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    provenance: Mapped[str] = mapped_column(String(160))


class SupplierVolumeDiscount(Base):
    __tablename__ = "supplier_volume_discounts"
    __table_args__ = (
        UniqueConstraint("profile_id", "minimum_quantity"),
        CheckConstraint("minimum_quantity > 0 AND discount_fraction >= 0 AND discount_fraction < 1",
                        name="ck_supplier_discount_values"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("supplier_commercial_profiles.id"))
    minimum_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    discount_fraction: Mapped[Decimal] = mapped_column(Numeric(7, 6))


class ProcurementRun(Base):
    __tablename__ = "procurement_runs"
    __table_args__ = (
        UniqueConstraint("company_id", "name"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_procurement_run_dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    inventory_run_id: Mapped[int] = mapped_column(ForeignKey("inventory_runs.id"), unique=True)
    economic_run_id: Mapped[int] = mapped_column(ForeignKey("economic_runs.id"))
    name: Mapped[str] = mapped_column(String(100))
    strategy: Mapped[str] = mapped_column(String(30))
    seed: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    configuration_version: Mapped[str] = mapped_column(String(40))
    configuration_hash: Mapped[str] = mapped_column(String(64))
    configuration_json: Mapped[str] = mapped_column(Text)
    inventory_fingerprint: Mapped[str] = mapped_column(String(64))
    delivery_simulated_through: Mapped[date | None] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(20), default="created")


class PurchaseRequisition(Base):
    __tablename__ = "purchase_requisitions"
    __table_args__ = (
        UniqueConstraint("run_id", "reference"),
        CheckConstraint("quantity > 0", name="ck_purchase_requisition_quantity"),
        CheckConstraint("priority IN ('low','normal','high','critical')", name="ck_purchase_requisition_priority"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    reference: Mapped[str] = mapped_column(String(100))
    request_date: Mapped[date] = mapped_column(Date)
    required_date: Mapped[date] = mapped_column(Date)
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    unit: Mapped[str] = mapped_column(String(20))
    priority: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(String(300))
    originating_reference: Mapped[str | None] = mapped_column(String(100))


class SupplierSelection(Base):
    __tablename__ = "supplier_selections"
    __table_args__ = (
        UniqueConstraint("requisition_id", "supplier_id"),
        CheckConstraint("allocation_quantity >= 0 AND score >= 0 AND score <= 1",
                        name="ck_supplier_selection_values"),
        CheckConstraint("status IN ('allocated','overridden','unfulfilled','not_selected')",
                        name="ck_supplier_selection_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    requisition_id: Mapped[int] = mapped_column(ForeignKey("purchase_requisitions.id"))
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"))
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_commercial_profiles.id"))
    allocation_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    score: Mapped[Decimal] = mapped_column(Numeric(9, 6), default=Decimal(0))
    status: Mapped[str] = mapped_column(String(20))
    reason_code: Mapped[str] = mapped_column(String(60))
    override_reason: Mapped[str | None] = mapped_column(String(300))
    price_snapshot_json: Mapped[str] = mapped_column(Text)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (UniqueConstraint("run_id", "reference"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    reference: Mapped[str] = mapped_column(String(100))
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    order_date: Mapped[date] = mapped_column(Date)
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    payment_days: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))


class PurchaseOrderLine(Base):
    __tablename__ = "purchase_order_lines"
    __table_args__ = (
        UniqueConstraint("run_id", "selection_id"),
        UniqueConstraint("run_id", "reference"),
        CheckConstraint("ordered_quantity > 0 AND unit_transaction_price > 0 AND fx_rate > 0",
                        name="ck_purchase_order_line_values"),
        CheckConstraint("freight_gbp >= 0 AND unit_gbp_equivalent > 0 AND expected_date >= order_date",
                        name="ck_purchase_order_line_dates_values"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"))
    selection_id: Mapped[int] = mapped_column(ForeignKey("supplier_selections.id"), unique=True)
    requisition_id: Mapped[int] = mapped_column(ForeignKey("purchase_requisitions.id"))
    profile_id: Mapped[int] = mapped_column(ForeignKey("supplier_commercial_profiles.id"))
    inventory_item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id"))
    reference: Mapped[str] = mapped_column(String(120))
    order_date: Mapped[date] = mapped_column(Date)
    required_date: Mapped[date] = mapped_column(Date)
    expected_date: Mapped[date] = mapped_column(Date)
    ordered_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    unit: Mapped[str] = mapped_column(String(20))
    unit_transaction_price: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    transaction_value: Mapped[Decimal] = mapped_column(MoneyType())
    unit_gbp_equivalent: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    order_date_gbp_value: Mapped[Decimal] = mapped_column(MoneyType())
    fx_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    fx_observation_date: Mapped[date] = mapped_column(Date)
    freight_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    price_components_json: Mapped[str] = mapped_column(Text)


class PurchaseOrderEvent(Base):
    __tablename__ = "purchase_order_events"
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key"),
        CheckConstraint(
            "action IN ('created','submitted','acknowledged','partially_received','fully_received','cancelled')",
                        name="ck_purchase_order_event_action"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"))
    action: Mapped[str] = mapped_column(String(20))
    event_date: Mapped[date] = mapped_column(Date)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str] = mapped_column(String(200))


class PurchaseOrderLineEvent(Base):
    __tablename__ = "purchase_order_line_events"
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key"),
        CheckConstraint("action = 'cancelled' AND quantity > 0", name="ck_purchase_order_line_event_values"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    line_id: Mapped[int] = mapped_column(ForeignKey("purchase_order_lines.id"))
    action: Mapped[str] = mapped_column(String(20))
    event_date: Mapped[date] = mapped_column(Date)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    reason: Mapped[str] = mapped_column(String(200))


class GoodsReceipt(Base):
    __tablename__ = "goods_receipts"
    __table_args__ = (
        UniqueConstraint("run_id", "idempotency_key"),
        UniqueConstraint("line_id", "sequence"),
        CheckConstraint(
            "delivered_quantity > 0 AND accepted_quantity >= 0 AND quarantined_quantity >= 0 "
            "AND rejected_quantity >= 0 AND delivered_quantity = accepted_quantity + quarantined_quantity + rejected_quantity",
            name="ck_goods_receipt_quantities",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("procurement_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"))
    line_id: Mapped[int] = mapped_column(ForeignKey("purchase_order_lines.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    expected_date: Mapped[date] = mapped_column(Date)
    actual_date: Mapped[date] = mapped_column(Date)
    simulated_at: Mapped[date] = mapped_column(Date)
    delivered_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    accepted_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    quarantined_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    rejected_quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    receipt_value_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    freight_capitalized_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    fx_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    fx_observation_date: Mapped[date] = mapped_column(Date)
    quality_reason: Mapped[str] = mapped_column(String(100))


class InventoryReceiptPosting(Base):
    __tablename__ = "inventory_receipt_postings"

    id: Mapped[int] = mapped_column(primary_key=True)
    goods_receipt_id: Mapped[int] = mapped_column(ForeignKey("goods_receipts.id"), unique=True)
    posted_date: Mapped[date] = mapped_column(Date)
    carrying_value_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    freight_capitalized_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    accepted_movement_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_movements.id"))
    quarantine_movement_id: Mapped[int | None] = mapped_column(ForeignKey("inventory_movements.id"))


@event.listens_for(PurchaseOrderEvent, "before_update")
@event.listens_for(PurchaseOrderEvent, "before_delete")
@event.listens_for(PurchaseOrderLineEvent, "before_update")
@event.listens_for(PurchaseOrderLineEvent, "before_delete")
@event.listens_for(GoodsReceipt, "before_update")
@event.listens_for(GoodsReceipt, "before_delete")
@event.listens_for(InventoryReceiptPosting, "before_update")
@event.listens_for(InventoryReceiptPosting, "before_delete")
def prevent_procurement_event_mutation(mapper, connection, target) -> None:
    raise ValueError(f"{target.__class__.__name__} records are immutable")
