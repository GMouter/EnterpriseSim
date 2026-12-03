"""Strict, validated model and scenario configuration."""

import json
from datetime import date
from importlib.resources import files
from pathlib import Path
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterprisesim.economics.definitions import BY_CODE

REGIMES = ("expansion", "normal", "slowdown", "recession", "recovery")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Shock(StrictModel):
    variable: str
    start: date
    magnitude: float
    duration: int = Field(ge=1, le=120)
    persistence: float = Field(ge=0, lt=1)
    recovery: Literal["exponential", "immediate"] = "exponential"

    @model_validator(mode="after")
    def valid(self) -> "Shock":
        if self.variable not in BY_CODE or self.start.day != 1 or not date(2021, 1, 1) <= self.start <= date(2030, 12, 1):
            raise ValueError("shock must target a known variable and a month within 2021-2030")
        if BY_CODE[self.variable].kind in ("index", "fx") and self.magnitude <= -1:
            raise ValueError("index and FX shock magnitudes are log changes and must exceed -1")
        return self


class RegimeOverride(StrictModel):
    start: date
    end: date
    regime: Literal["expansion", "normal", "slowdown", "recession", "recovery"]

    @model_validator(mode="after")
    def valid(self) -> "RegimeOverride":
        if self.start.day != 1 or self.end.day != 1 or not date(2021, 1, 1) <= self.start <= self.end <= date(2030, 12, 1):
            raise ValueError("regime override must cover valid months within the model horizon")
        return self


class Scenario(StrictModel):
    description: str = Field(min_length=1)
    shocks: list[Shock] = Field(default_factory=list)
    regime_overrides: list[RegimeOverride] = Field(default_factory=list)

    @model_validator(mode="after")
    def no_overlaps(self) -> "Scenario":
        windows = sorted(self.regime_overrides, key=lambda x: x.start)
        if any(a.end >= b.start for a, b in zip(windows, windows[1:])):
            raise ValueError("regime override periods must not overlap")
        return self


class Relationships(StrictModel):
    ppi_energy: float = Field(default=0.25, ge=0, le=5)
    wage_cpi: float = Field(default=0.025, ge=0, le=1)
    policy_cpi: float = Field(default=0.5, ge=0, le=5)
    fx_rate_differential: float = Field(default=0.0015, ge=0, le=1)
    commodity_activity: float = Field(default=0.002, ge=0, le=1)
    commodity_ppi: float = Field(default=0.001, ge=0, le=1)
    demand_gdp: float = Field(default=0.35, ge=0, le=5)
    demand_rate: float = Field(default=0.001, ge=0, le=1)
    demand_reversion: float = Field(default=0.02, ge=0, le=1)


class ModelConfig(StrictModel):
    seed: int = Field(ge=0, le=2147483647, strict=True)
    transition: list[list[float]]
    regime_gdp_shift: dict[str, float]
    correlation: list[list[float]]
    gdp_persistence: float = Field(ge=0, lt=1)
    inflation_persistence: float = Field(ge=0, lt=1)
    rate_persistence: float = Field(ge=0, lt=1)
    index_reversion: float = Field(ge=0, le=1)
    innovation_scale: float = Field(ge=0, le=2)
    relationships: Relationships = Field(default_factory=Relationships)
    scenarios: dict[str, Scenario]

    @model_validator(mode="after")
    def matrices(self) -> "ModelConfig":
        trans = np.asarray(self.transition, dtype=float)
        if trans.shape != (5, 5) or not np.isfinite(trans).all() or (trans < 0).any() or not np.allclose(trans.sum(axis=1), 1, atol=1e-10, rtol=0):
            raise ValueError("transition must be a nonnegative 5x5 row-stochastic matrix")
        corr = np.asarray(self.correlation, dtype=float)
        if (corr.shape != (4, 4) or not np.isfinite(corr).all()
                or not np.allclose(corr, corr.T, atol=1e-10, rtol=0)
                or not np.allclose(np.diag(corr), 1, atol=1e-10, rtol=0)
                or np.linalg.eigvalsh(corr).min() < -1e-10):
            raise ValueError("correlation must be a symmetric positive semidefinite 4x4 correlation matrix")
        if set(self.regime_gdp_shift) != set(REGIMES):
            raise ValueError("a GDP shift is required for every regime")
        if not self.scenarios or any(not name.strip() for name in self.scenarios):
            raise ValueError("at least one named scenario is required")
        return self


def load_economic_config(path: str | Path | None = None) -> ModelConfig:
    content = (files("enterprisesim").joinpath("data", "economics.json").read_text(encoding="utf-8")
               if path is None else Path(path).read_text(encoding="utf-8"))
    return ModelConfig.model_validate(json.loads(content))
