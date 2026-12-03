"""Company demand runs and unaccepted purchase requests."""

from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class CompanySimulationRun(Base):
    __tablename__ = "company_simulation_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    economic_run_id: Mapped[int] = mapped_column(ForeignKey("economic_runs.id"))
    manufacturing_revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"))
    manufacturing_version: Mapped[str] = mapped_column(String(100))
    manufacturing_hash: Mapped[str] = mapped_column(String(64))
    master_hash: Mapped[str] = mapped_column(String(64))
    economic_hash: Mapped[str] = mapped_column(String(64))
    configuration_hash: Mapped[str] = mapped_column(String(64))
    configuration_json: Mapped[str] = mapped_column(Text)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    seed: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    __table_args__ = (CheckConstraint("start_date <= end_date AND seed >= 0", name="ck_company_run_dates_seed"),)


class ExpectedDemand(Base):
    __tablename__ = "expected_demand"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    month: Mapped[date] = mapped_column(Date)
    expected_quantity: Mapped[float] = mapped_column(Float)
    reference_price: Mapped[Decimal] = mapped_column(MoneyType())
    __table_args__ = (
        UniqueConstraint("run_id", "customer_id", "product_id", "month", name="uq_expected_demand"),
        CheckConstraint("expected_quantity >= 0 AND reference_price > 0", name="ck_expected_demand_values"),
    )


class PurchaseRequest(Base):
    __tablename__ = "purchase_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    reference: Mapped[str] = mapped_column(String(100))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    request_date: Mapped[date] = mapped_column(Date)
    delivery_date: Mapped[date] = mapped_column(Date)
    quantity: Mapped[int] = mapped_column(Integer)
    reference_price: Mapped[Decimal] = mapped_column(MoneyType())
    reference_value: Mapped[Decimal] = mapped_column(MoneyType())
    __table_args__ = (
        UniqueConstraint("run_id", "reference", name="uq_purchase_request_reference"),
        CheckConstraint("quantity > 0 AND reference_price > 0 AND reference_value > 0 AND delivery_date >= request_date",
                        name="ck_purchase_request_values"),
    )
