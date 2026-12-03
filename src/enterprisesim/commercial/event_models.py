"""Run-scoped commercial events and immutable customer-state projections."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, Float, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base


class CommercialEventRun(Base):
    __tablename__ = "commercial_event_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"), unique=True)
    mode: Mapped[str] = mapped_column(String(20))
    config_version: Mapped[str] = mapped_column(String(100))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    event_seed: Mapped[int | None] = mapped_column(Integer)
    __table_args__ = (
        CheckConstraint("mode IN ('explicit','stochastic')", name="ck_commercial_event_run_mode"),
        CheckConstraint("event_seed IS NULL OR event_seed >= 0", name="ck_commercial_event_seed"),
    )


class CommercialEvent(Base):
    __tablename__ = "commercial_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_run_id: Mapped[int] = mapped_column(ForeignKey("commercial_event_runs.id"))
    event_key: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(40))
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    region: Mapped[str | None] = mapped_column(String(30), nullable=True)
    effective_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    severity: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    parameters_json: Mapped[str] = mapped_column(Text)
    reason_code: Mapped[str] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(20))
    config_hash: Mapped[str] = mapped_column(String(64))
    __table_args__ = (
        UniqueConstraint("event_run_id", "event_key", name="uq_commercial_event_key"),
        CheckConstraint(
            "event_type IN ('customer_acquisition','customer_loss','customer_expansion',"
            "'customer_contraction','major_contract_award','contract_cancellation',"
            "'credit_deterioration','customer_insolvency','competitive_pressure',"
            "'relationship_improvement')",
            name="ck_commercial_event_type",
        ),
        CheckConstraint("source IN ('stochastic','explicit')", name="ck_commercial_event_source"),
        CheckConstraint("severity >= 0 AND (end_date IS NULL OR end_date >= effective_date)",
                        name="ck_commercial_event_dates_severity"),
    )


class CustomerStateProjection(Base):
    __tablename__ = "customer_state_projections"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    event_id: Mapped[int | None] = mapped_column(ForeignKey("commercial_events.id"), nullable=True)
    effective_date: Mapped[date] = mapped_column(Date)
    sequence: Mapped[int] = mapped_column(Integer)
    activity_status: Mapped[str] = mapped_column(String(20))
    demand_multiplier: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    relationship_delta: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    price_sensitivity_multiplier: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    credit_risk: Mapped[str] = mapped_column(String(20))
    credit_restricted: Mapped[bool] = mapped_column(Boolean)
    __table_args__ = (
        UniqueConstraint("company_run_id", "customer_id", "effective_date", "sequence",
                         name="uq_customer_state_projection"),
        CheckConstraint("sequence >= 0 AND demand_multiplier >= 0 AND price_sensitivity_multiplier >= 0",
                        name="ck_customer_state_multipliers"),
        CheckConstraint("activity_status IN ('active','inactive')", name="ck_customer_state_activity"),
        CheckConstraint("credit_risk IN ('low','medium','high')", name="ck_customer_state_risk"),
    )


class ContractDemand(Base):
    __tablename__ = "commercial_contract_demand"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    event_id: Mapped[int] = mapped_column(ForeignKey("commercial_events.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    month: Mapped[date] = mapped_column(Date)
    expected_quantity: Mapped[float] = mapped_column(Float)
    __table_args__ = (
        UniqueConstraint("company_run_id", "event_id", "month", name="uq_contract_demand_month"),
        CheckConstraint("expected_quantity >= 0", name="ck_contract_demand_quantity"),
    )
