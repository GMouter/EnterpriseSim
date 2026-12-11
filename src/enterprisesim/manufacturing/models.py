"""Planning master data linked to the existing company and commercial records."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base
from enterprisesim.money import MoneyType


class FactoryProfile(Base):
    __tablename__ = "factory_profiles"
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(10), unique=True)
    location: Mapped[str] = mapped_column(String(100))
    employees: Mapped[int] = mapped_column(Integer)


class CostCentre(Base):
    __tablename__ = "cost_centres"
    id: Mapped[int] = mapped_column(primary_key=True)
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"))
    code: Mapped[str] = mapped_column(String(20), unique=True)
    __table_args__ = (UniqueConstraint("facility_id", "department_id"),)


class ProductProfile(Base):
    __tablename__ = "product_profiles"
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), primary_key=True)
    sku: Mapped[str] = mapped_column(String(20), unique=True)
    description: Mapped[str] = mapped_column(String(300))
    product_type: Mapped[str] = mapped_column(String(20))
    unit: Mapped[str] = mapped_column(String(20))
    facility_id: Mapped[int | None] = mapped_column(ForeignKey("facilities.id"))
    selling_price: Mapped[Decimal] = mapped_column(MoneyType())
    standard_cost: Mapped[Decimal] = mapped_column(MoneyType())
    target_margin: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    lead_days: Mapped[int] = mapped_column(Integer)
    batch_size: Mapped[int] = mapped_column(Integer)
    seasonality: Mapped[str] = mapped_column(String(200))
    regional_exposure: Mapped[str] = mapped_column(String(200))
    demand_sensitivity: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    pricing_sensitivity: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    warranty_months: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean)
    __table_args__ = (
        CheckConstraint("product_type IN ('manufactured', 'resale', 'service')", name="ck_product_type"),
        CheckConstraint("selling_price > 0 AND standard_cost >= 0 AND batch_size > 0 AND lead_days >= 0", name="ck_product_profile_values"),
    )


class Material(Base):
    __tablename__ = "materials"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    description: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(80))
    unit: Mapped[str] = mapped_column(String(20))
    purchase_price: Mapped[Decimal] = mapped_column(MoneyType())
    currency_code: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    lead_days: Mapped[int] = mapped_column(Integer)
    minimum_order: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    safety_stock: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    economic_index: Mapped[str] = mapped_column(String(50))
    storage: Mapped[str] = mapped_column(String(100))
    __table_args__ = (CheckConstraint("purchase_price > 0 AND lead_days > 0 AND minimum_order > 0 AND safety_stock >= 0", name="ck_material_values"),)


class BomVersion(Base):
    __tablename__ = "bom_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    version: Mapped[str] = mapped_column(String(20))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    __table_args__ = (UniqueConstraint("product_id", "version"), CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_bom_dates"))


class BomLine(Base):
    __tablename__ = "bom_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    bom_id: Mapped[int] = mapped_column(ForeignKey("bom_versions.id"))
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"))
    operation_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    unit: Mapped[str] = mapped_column(String(20))
    scrap_rate: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    __table_args__ = (UniqueConstraint("bom_id", "material_id"),
                      CheckConstraint("quantity > 0 AND scrap_rate >= 0 AND scrap_rate < 1", name="ck_bom_line_values"))


class WorkCentre(Base):
    __tablename__ = "work_centres"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    facility_id: Mapped[int] = mapped_column(ForeignKey("facilities.id"))
    name: Mapped[str] = mapped_column(String(100))
    machine_count: Mapped[int] = mapped_column(Integer)
    shifts_per_day: Mapped[int] = mapped_column(Integer)
    shift_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    days_per_year: Mapped[int] = mapped_column(Integer)
    maintenance_fraction: Mapped[Decimal] = mapped_column(Numeric(6, 5))
    operators_per_shift: Mapped[int] = mapped_column(Integer)
    machine_hour_cost: Mapped[Decimal] = mapped_column(MoneyType())
    __table_args__ = (CheckConstraint("machine_count > 0 AND shifts_per_day > 0 AND shift_hours > 0 AND days_per_year > 0 AND maintenance_fraction >= 0 AND maintenance_fraction < 1 AND operators_per_shift > 0 AND machine_hour_cost > 0", name="ck_work_centre_values"),)


class RoutingOperation(Base):
    __tablename__ = "routing_operations"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    sequence: Mapped[int] = mapped_column(Integer)
    work_centre_id: Mapped[int] = mapped_column(ForeignKey("work_centres.id"))
    operation: Mapped[str] = mapped_column(String(60))
    setup_hours: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    machine_hours: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    labour_hours: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    yield_fraction: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    skill: Mapped[str] = mapped_column(String(80))
    __table_args__ = (UniqueConstraint("product_id", "sequence"),
                      CheckConstraint("sequence > 0 AND setup_hours >= 0 AND machine_hours > 0 AND labour_hours > 0 AND yield_fraction > 0 AND yield_fraction <= 1", name="ck_routing_values"))


class WorkforcePlan(Base):
    __tablename__ = "workforce_plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    cost_centre_id: Mapped[int] = mapped_column(ForeignKey("cost_centres.id"), unique=True)
    category: Mapped[str] = mapped_column(String(60))
    headcount: Mapped[int] = mapped_column(Integer)
    annual_salary: Mapped[Decimal] = mapped_column(MoneyType())
    employer_fraction: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    weekly_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    shifts: Mapped[str] = mapped_column(String(60))
    skill: Mapped[str] = mapped_column(String(80))
    labour_type: Mapped[str] = mapped_column(String(20))
    __table_args__ = (CheckConstraint("headcount > 0 AND annual_salary > 0 AND weekly_hours > 0 AND employer_fraction >= 0", name="ck_workforce_values"),)


class CustomerProfile(Base):
    __tablename__ = "customer_profiles"
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    country: Mapped[str] = mapped_column(String(80))
    region: Mapped[str] = mapped_column(String(30))
    industry: Mapped[str] = mapped_column(String(80))
    size: Mapped[str] = mapped_column(String(20))
    risk: Mapped[str] = mapped_column(String(20))
    credit_limit: Mapped[Decimal] = mapped_column(MoneyType())
    payment_days: Mapped[int] = mapped_column(Integer)
    preference: Mapped[str] = mapped_column(String(100))
    demand_weight: Mapped[Decimal] = mapped_column(Numeric(14, 10))
    price_sensitivity: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    economic_sensitivity: Mapped[Decimal] = mapped_column(Numeric(7, 4))


class SupplierProfile(Base):
    __tablename__ = "supplier_profiles"
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    country: Mapped[str] = mapped_column(String(80))
    region: Mapped[str] = mapped_column(String(30))
    payment_days: Mapped[int] = mapped_column(Integer)
    credit_terms: Mapped[str] = mapped_column(String(100))
    lead_days: Mapped[int] = mapped_column(Integer)
    reliability: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    quality: Mapped[Decimal] = mapped_column(Numeric(7, 6))
    minimum_order: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    risk: Mapped[str] = mapped_column(String(20))
    index_sensitivity: Mapped[Decimal] = mapped_column(Numeric(7, 4))


class SupplierMaterial(Base):
    __tablename__ = "supplier_materials"
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("materials.id"), primary_key=True)
