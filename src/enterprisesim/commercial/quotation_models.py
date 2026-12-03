"""Run-isolated opportunities, quotation snapshots and lifecycle events."""

from datetime import date
from sqlalchemy import CheckConstraint, Date, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from enterprisesim.models import Base


class QuotationRun(Base):
    __tablename__ = "quotation_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    pricing_run_id: Mapped[int] = mapped_column(ForeignKey("pricing_runs.id"))
    company_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    config_version: Mapped[str] = mapped_column(String(100))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    pricing_hash: Mapped[str] = mapped_column(String(64))
    horizon: Mapped[date] = mapped_column(Date)
    seed: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(20))


class QuotationOpportunity(Base):
    __tablename__ = "quotation_opportunities"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("quotation_runs.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("price_proposals.id"))
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id"))
    reason: Mapped[str] = mapped_column(String(50))
    __table_args__ = (UniqueConstraint("run_id", "proposal_id", name="uq_quotation_opportunity_proposal"),)


class Quotation(Base):
    __tablename__ = "quotations"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("quotation_runs.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("price_proposals.id"))
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    reference: Mapped[str] = mapped_column(String(120))
    issue_date: Mapped[date] = mapped_column(Date)
    expiry_date: Mapped[date] = mapped_column(Date)
    snapshot_json: Mapped[str] = mapped_column(Text)
    probability: Mapped[float] = mapped_column(Float)
    decision_draw: Mapped[float | None] = mapped_column(Float)
    response_delay: Mapped[int | None] = mapped_column(Integer)
    __table_args__ = (
        UniqueConstraint("run_id", "proposal_id", name="uq_quotation_proposal"),
        UniqueConstraint("run_id", "reference", name="uq_quotation_reference"),
        CheckConstraint("expiry_date >= issue_date AND probability >= 0 AND probability <= 1",
                        name="ck_quotation_values"),
    )


class QuotationEvent(Base):
    __tablename__ = "quotation_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    quotation_id: Mapped[int] = mapped_column(ForeignKey("quotations.id"))
    event_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(String(60))
    __table_args__ = (
        UniqueConstraint("quotation_id", name="uq_quotation_terminal_event"),
        CheckConstraint("status IN ('accepted','rejected','expired','withdrawn')", name="ck_quotation_event_status"),
    )
