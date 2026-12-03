"""Run-isolated credit exposure, decisions, overrides and reservation events."""

from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class CreditExposureSnapshot(Base):
    __tablename__ = "credit_exposure_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    snapshot_date: Mapped[date] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(40))
    health_profile: Mapped[str] = mapped_column(String(20))
    reference_amount_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    config_version: Mapped[str] = mapped_column(String(100))
    config_hash: Mapped[str] = mapped_column(String(64))
    __table_args__ = (
        CheckConstraint("source IN ('synthetic_demonstration','simulated_receivables')",
                        name="ck_credit_snapshot_source"),
        CheckConstraint("reference_amount_gbp > 0", name="ck_credit_snapshot_amount"),
    )


class CustomerCreditExposure(Base):
    __tablename__ = "customer_credit_exposures"
    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("credit_exposure_snapshots.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    current_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    overdue_1_30_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    overdue_31_plus_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    max_overdue_days: Mapped[int] = mapped_column(Integer)
    risk_classification: Mapped[str] = mapped_column(String(20))
    payment_days: Mapped[int] = mapped_column(Integer)
    __table_args__ = (
        UniqueConstraint("snapshot_id", "customer_id", name="uq_credit_exposure_customer"),
        CheckConstraint("current_gbp >= 0 AND overdue_1_30_gbp >= 0 AND overdue_31_plus_gbp >= 0 "
                        "AND max_overdue_days >= 0 AND payment_days >= 0", name="ck_credit_exposure_amounts"),
    )


class CreditRun(Base):
    __tablename__ = "credit_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    order_run_id: Mapped[int] = mapped_column(ForeignKey("sales_order_runs.id"))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("credit_exposure_snapshots.id"))
    policy_name: Mapped[str] = mapped_column(String(40))
    policy_version: Mapped[str] = mapped_column(String(100))
    policy_hash: Mapped[str] = mapped_column(String(64))
    policy_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    horizon: Mapped[date] = mapped_column(Date)


class CreditDecision(Base):
    __tablename__ = "credit_decisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    decision_date: Mapped[date] = mapped_column(Date)
    sequence: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    policy_version: Mapped[str] = mapped_column(String(100))
    credit_limit_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    receivables_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    overdue_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    reservations_before_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    exposure_before_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    proposed_additional_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    exposure_after_approval_gbp: Mapped[Decimal | None] = mapped_column(MoneyType(), nullable=True)
    available_credit_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    overdue_ratio: Mapped[Decimal] = mapped_column(Numeric(12, 8))
    max_overdue_days: Mapped[int] = mapped_column(Integer)
    payment_days: Mapped[int] = mapped_column(Integer)
    risk_classification: Mapped[str] = mapped_column(String(20))
    reason_codes_json: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        UniqueConstraint("run_id", "order_id", "sequence", name="uq_credit_decision_sequence"),
        CheckConstraint("status IN ('approved','held','rejected')", name="ck_credit_decision_status"),
        CheckConstraint("sequence > 0 AND max_overdue_days >= 0 AND payment_days >= 0 AND credit_limit_gbp >= 0 "
                        "AND receivables_gbp >= 0 AND overdue_gbp >= 0 AND reservations_before_gbp >= 0 "
                        "AND exposure_before_gbp >= 0 AND proposed_additional_gbp >= 0 "
                        "AND overdue_ratio >= 0",
                        name="ck_credit_decision_amounts"),
    )


class CreditManualOverride(Base):
    __tablename__ = "credit_manual_overrides"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    decision_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))
    authorized_by: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(String(500))
    __table_args__ = (
        CheckConstraint("status IN ('approved','held','rejected')", name="ck_credit_override_status"),
        UniqueConstraint("run_id", "order_id", "decision_date", name="uq_credit_override_date"),
    )


class CreditReservation(Base):
    __tablename__ = "credit_reservations"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("credit_runs.id"))
    order_id: Mapped[int] = mapped_column(ForeignKey("sales_orders.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    original_quantity: Mapped[int] = mapped_column(Integer)
    original_transaction_amount: Mapped[Decimal] = mapped_column(MoneyType())
    original_gbp_amount: Mapped[Decimal] = mapped_column(MoneyType())
    created_date: Mapped[date] = mapped_column(Date)
    __table_args__ = (
        UniqueConstraint("run_id", "order_id", name="uq_credit_reservation_order"),
        CheckConstraint("original_quantity > 0 AND original_transaction_amount >= 0 AND original_gbp_amount >= 0",
                        name="ck_credit_reservation_amounts"),
    )


class CreditReservationEvent(Base):
    __tablename__ = "credit_reservation_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("credit_reservations.id"))
    event_date: Mapped[date] = mapped_column(Date)
    event_type: Mapped[str] = mapped_column(String(20))
    transaction_amount: Mapped[Decimal] = mapped_column(MoneyType())
    gbp_amount: Mapped[Decimal] = mapped_column(MoneyType())
    quantity: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(120))
    reason: Mapped[str] = mapped_column(String(100))
    __table_args__ = (
        UniqueConstraint("reservation_id", "idempotency_key", name="uq_credit_reservation_event_key"),
        CheckConstraint("event_type IN ('reserve','release') AND transaction_amount >= 0 "
                        "AND gbp_amount >= 0 AND quantity >= 0", name="ck_credit_reservation_event"),
    )
