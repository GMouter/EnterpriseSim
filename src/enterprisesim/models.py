"""Relational master data and journal ledger."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from enterprisesim.money import MoneyType


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    headquarters: Mapped[str] = mapped_column(String(200))
    industry: Mapped[str] = mapped_column(String(200))
    reporting_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    annual_revenue_target: Mapped[Decimal] = mapped_column(MoneyType())
    employee_count: Mapped[int] = mapped_column(Integer)
    facility_count: Mapped[int] = mapped_column(Integer)
    gross_margin_target: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    ebitda_margin_target: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    random_seed: Mapped[int] = mapped_column(Integer)


class Currency(Base):
    __tablename__ = "currencies"
    code: Mapped[str] = mapped_column(String(3), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class ExchangeRate(Base):
    __tablename__ = "exchange_rates"
    __table_args__ = (
        UniqueConstraint("base_currency", "quote_currency", "rate_date"),
        CheckConstraint("rate > 0", name="ck_exchange_rate_positive"),
        CheckConstraint("base_currency <> quote_currency", name="ck_exchange_rate_distinct"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    base_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    quote_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    rate_date: Mapped[date] = mapped_column(Date)
    rate: Mapped[Decimal] = mapped_column(Numeric(20, 10))


class Facility(Base):
    __tablename__ = "facilities"
    __table_args__ = (UniqueConstraint("company_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))
    location: Mapped[str] = mapped_column(String(200))


class Department(Base):
    __tablename__ = "departments"
    __table_args__ = (UniqueConstraint("company_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))


class ProductDivision(Base):
    __tablename__ = "product_divisions"
    __table_args__ = (UniqueConstraint("company_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))
    annual_revenue_target: Mapped[Decimal] = mapped_column(MoneyType())


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("division_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    division_id: Mapped[int] = mapped_column(ForeignKey("product_divisions.id"))
    name: Mapped[str] = mapped_column(String(200))


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("company_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (UniqueConstraint("company_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))


class FiscalPeriod(Base):
    __tablename__ = "fiscal_periods"
    __table_args__ = (
        UniqueConstraint("company_id", "year"),
        CheckConstraint("start_date <= end_date", name="ck_period_dates"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    year: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    is_open: Mapped[bool] = mapped_column(Boolean, default=True)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("company_id", "code"),
        CheckConstraint("classification IN ('asset', 'liability', 'equity', 'revenue', 'expense')", name="ck_account_class"),
        CheckConstraint("normal_balance IN ('debit', 'credit')", name="ck_account_normal"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(200))
    classification: Mapped[str] = mapped_column(String(20))
    normal_balance: Mapped[str] = mapped_column(String(6))
    is_postable: Mapped[bool] = mapped_column(Boolean, default=True)


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    __table_args__ = (UniqueConstraint("company_id", "reference", name="uq_journal_reference"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    period_id: Mapped[int] = mapped_column(ForeignKey("fiscal_periods.id"))
    reference: Mapped[str] = mapped_column(String(100))
    posting_date: Mapped[date] = mapped_column(Date)
    description: Mapped[str] = mapped_column(String(500))
    lines: Mapped[list["JournalLine"]] = relationship(back_populates="entry", cascade="all, delete-orphan")


class JournalLine(Base):
    __tablename__ = "journal_lines"
    __table_args__ = (
        CheckConstraint("(debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0)", name="ck_line_one_positive_side"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("journal_entries.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    debit: Mapped[Decimal] = mapped_column(MoneyType())
    credit: Mapped[Decimal] = mapped_column(MoneyType())
    entry: Mapped[JournalEntry] = relationship(back_populates="lines")
