"""Run-scoped economic storage, independent of the accounting ledger."""

from datetime import date

from sqlalchemy import Date, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base


class EconomicVariable(Base):
    __tablename__ = "economic_variables"
    code: Mapped[str] = mapped_column(String(50), primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    unit: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(30))
    frequency: Mapped[str] = mapped_column(String(20))
    minimum: Mapped[float] = mapped_column(Float)
    maximum: Mapped[float] = mapped_column(Float)


class EconomicScenario(Base):
    __tablename__ = "economic_scenarios"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    definition_json: Mapped[str] = mapped_column(Text)


class EconomicShock(Base):
    __tablename__ = "economic_shocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    scenario_id: Mapped[int] = mapped_column(ForeignKey("economic_scenarios.id"))
    variable_code: Mapped[str] = mapped_column(ForeignKey("economic_variables.code"))
    start_date: Mapped[date] = mapped_column(Date)
    magnitude: Mapped[float] = mapped_column(Float)
    duration: Mapped[int] = mapped_column(Integer)
    persistence: Mapped[float] = mapped_column(Float)
    recovery: Mapped[str] = mapped_column(String(20))


class EconomicRun(Base):
    __tablename__ = "economic_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    mode: Mapped[str] = mapped_column(String(20))
    seed: Mapped[int | None] = mapped_column(Integer)
    scenario_id: Mapped[int | None] = mapped_column(ForeignKey("economic_scenarios.id"))
    config_json: Mapped[str] = mapped_column(Text)


class EconomicRegime(Base):
    __tablename__ = "economic_regimes"
    __table_args__ = (UniqueConstraint("run_id", "month"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("economic_runs.id"))
    month: Mapped[date] = mapped_column(Date)
    regime: Mapped[str] = mapped_column(String(20))


class EconomicObservation(Base):
    __tablename__ = "economic_observations"
    __table_args__ = (UniqueConstraint("run_id", "month", "variable_code"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("economic_runs.id"))
    month: Mapped[date] = mapped_column(Date)
    variable_code: Mapped[str] = mapped_column(ForeignKey("economic_variables.code"))
    value: Mapped[float] = mapped_column(Float)
    classification: Mapped[str] = mapped_column(String(30))
    source: Mapped[str] = mapped_column(String(200))
    observation_date: Mapped[date] = mapped_column(Date)
    release_date: Mapped[date | None] = mapped_column(Date)
    source_unit: Mapped[str] = mapped_column(String(100))
    transformation: Mapped[str] = mapped_column(String(200))
