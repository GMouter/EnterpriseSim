"""Immutable-by-convention run-scoped proposals, never orders or journals."""

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from enterprisesim.models import Base


class PricingRun(Base):
    __tablename__ = "pricing_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    demand_run_id: Mapped[int] = mapped_column(ForeignKey("company_simulation_runs.id"))
    version: Mapped[str] = mapped_column(String(100))
    config_hash: Mapped[str] = mapped_column(String(64))
    config_json: Mapped[str] = mapped_column(Text)
    input_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20))


class PriceProposal(Base):
    __tablename__ = "price_proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    pricing_run_id: Mapped[int] = mapped_column(ForeignKey("pricing_runs.id"))
    request_id: Mapped[int] = mapped_column(ForeignKey("purchase_requests.id"))
    result_json: Mapped[str] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("pricing_run_id", "request_id", name="uq_price_run_request"),)
