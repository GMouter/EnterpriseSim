"""Run-isolated sales orders and dated commercial events."""

from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class OrderRun(Base):
    __tablename__ = "sales_order_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    quotation_run_id: Mapped[int] = mapped_column(ForeignKey("quotation_runs.id"))
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    created_through: Mapped[date] = mapped_column(Date)
    horizon: Mapped[date] = mapped_column(Date)
    config_version: Mapped[str] = mapped_column(String(100))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    manufacturing_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20))
    __table_args__ = (
        CheckConstraint("created_through <= horizon", name="ck_order_run_dates"),
    )


class SalesOrder(Base):
    __tablename__ = "sales_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("sales_order_runs.id"))
    quotation_id: Mapped[int] = mapped_column(ForeignKey("quotations.id"))
    quotation_run_id: Mapped[int] = mapped_column(ForeignKey("quotation_runs.id"))
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    reference: Mapped[str] = mapped_column(String(120))
    created_date: Mapped[date] = mapped_column(Date)
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    transaction_total: Mapped[Decimal] = mapped_column(MoneyType())
    frozen_gbp_total: Mapped[Decimal] = mapped_column(MoneyType())
    original_fx_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    fx_observation_date: Mapped[date] = mapped_column(Date)
    payment_days: Mapped[int] = mapped_column(Integer)
    commercial_priority: Mapped[str] = mapped_column(String(30))
    commercial_status: Mapped[str] = mapped_column(String(30))
    credit_status: Mapped[str] = mapped_column(String(30))
    fulfilment_status: Mapped[str] = mapped_column(String(30))
    initial_credit_status: Mapped[str] = mapped_column(String(30))
    __table_args__ = (
        UniqueConstraint("run_id", "quotation_id", name="uq_order_run_quotation"),
        UniqueConstraint("run_id", "reference", name="uq_order_run_reference"),
        CheckConstraint("transaction_total >= 0 AND frozen_gbp_total >= 0 AND payment_days >= 0",
                        name="ck_order_totals"),
        CheckConstraint("initial_credit_status = 'pending_approval' AND credit_status IN "
                        "('pending_approval','released','on_hold') AND commercial_status IN ('open','cancelled') "
                        "AND fulfilment_status IN ('unfulfilled','partially_fulfilled','fulfilled')",
                        name="ck_order_lifecycle_status"),
    )


class SalesOrderLine(Base):
    __tablename__ = "sales_order_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    quotation_id: Mapped[int] = mapped_column(ForeignKey("quotations.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("price_proposals.id"))
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    facility_id: Mapped[int | None] = mapped_column(ForeignKey("facilities.id"))
    sku: Mapped[str] = mapped_column(String(20))
    unit: Mapped[str] = mapped_column(String(20))
    ordered_quantity: Mapped[int] = mapped_column(Integer)
    transaction_unit_price: Mapped[Decimal] = mapped_column(MoneyType())
    transaction_total: Mapped[Decimal] = mapped_column(MoneyType())
    frozen_gbp_unit_price: Mapped[Decimal] = mapped_column(MoneyType())
    frozen_gbp_total: Mapped[Decimal] = mapped_column(MoneyType())
    estimated_standard_cost_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    requested_delivery_date: Mapped[date] = mapped_column(Date)
    indicative_planned_delivery_date: Mapped[date] = mapped_column(Date)
    customer_region: Mapped[str] = mapped_column(String(30))
    product_type: Mapped[str] = mapped_column(String(20))
    __table_args__ = (
        CheckConstraint("ordered_quantity > 0 AND transaction_unit_price > 0 AND transaction_total > 0",
                        name="ck_order_line_quantity_prices"),
        CheckConstraint("frozen_gbp_unit_price > 0 AND frozen_gbp_total > 0 AND "
                        "(estimated_standard_cost_gbp IS NULL OR estimated_standard_cost_gbp >= 0)",
                        name="ck_order_line_gbp_cost"),
    )


class SalesOrderEvent(Base):
    __tablename__ = "sales_order_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    event_date: Mapped[date] = mapped_column(Date)
    event_type: Mapped[str] = mapped_column(String(30))
    value: Mapped[str] = mapped_column(String(30))
    reason: Mapped[str] = mapped_column(String(100))
    __table_args__ = (
        CheckConstraint("event_type = 'credit_status' AND value IN "
                        "('pending_approval','released','on_hold')", name="ck_order_event_values"),
    )


class SalesOrderCancellation(Base):
    __tablename__ = "sales_order_cancellations"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_line_id: Mapped[int] = mapped_column(ForeignKey("sales_order_lines.id"))
    event_date: Mapped[date] = mapped_column(Date)
    quantity: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(100))
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_cancellation_quantity"),
    )
