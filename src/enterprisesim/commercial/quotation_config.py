"""Synthetic, explicitly uncalibrated quotation conversion assumptions."""

import json
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator


class QuotationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=100)
    validity_days: int = Field(ge=1, le=365)
    intercept: float = Field(ge=-20, le=20)
    price_coefficient: float = Field(ge=0, le=20)
    relationship_by_size: dict[str, float]
    propensity_by_customer: dict[str, float]
    lead_time_coefficient: float = Field(ge=0, le=10)
    competitor_lead_days: int = Field(ge=1, le=365)
    market_index: str
    market_region_factor: dict[str, float]
    response_days_by_size: dict[str, list[int]]

    @model_validator(mode="after")
    def valid_assumptions(self):
        sizes = {"small", "medium", "large"}
        if set(self.relationship_by_size) != sizes or set(self.response_days_by_size) != sizes:
            raise ValueError("relationship and response assumptions must cover customer sizes")
        if any(not days or any(d < 0 or d > 365 for d in days) for days in self.response_days_by_size.values()):
            raise ValueError("response distributions require nonnegative delays up to 365 days")
        if set(self.market_region_factor) != {"UK", "Europe", "North America"} or any(v <= 0 for v in self.market_region_factor.values()):
            raise ValueError("positive market factors required for every region")
        if self.market_index not in {"freight_index", "steel_index", "electronics_index"}:
            raise ValueError("market index must be a supported price level")
        return self


def load_quotation_config(path: str | Path | None = None) -> QuotationConfig:
    content = files("enterprisesim").joinpath("data", "quotation.json").read_text(encoding="utf-8") if path is None else Path(path).read_text(encoding="utf-8")
    return QuotationConfig.model_validate_json(content)


def canonical_config(config: QuotationConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
