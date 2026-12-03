"""Opening receivables supporting the existing general-ledger balance."""

from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class OpeningReceivable(Base):
    __tablename__ = "opening_receivables"
    __table_args__ = (
        UniqueConstraint("company_id", "reference"),
        UniqueConstraint("company_id", "customer_id"),
        CheckConstraint("original_amount > 0 AND outstanding_amount > 0 AND outstanding_amount <= original_amount AND carrying_gbp > 0",
                        name="ck_opening_receivable_amounts"),
        CheckConstraint("invoice_date < '2021-01-01' AND due_date >= invoice_date",
                        name="ck_opening_receivable_dates"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    reference: Mapped[str] = mapped_column(String(100))
    invoice_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date] = mapped_column(Date)
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    original_amount: Mapped[Decimal] = mapped_column(MoneyType())
    outstanding_amount: Mapped[Decimal] = mapped_column(MoneyType())
    carrying_gbp: Mapped[Decimal] = mapped_column(MoneyType())
    risk: Mapped[str] = mapped_column(String(20))
    provenance: Mapped[str] = mapped_column(String(100))
