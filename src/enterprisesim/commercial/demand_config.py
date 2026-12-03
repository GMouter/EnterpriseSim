"""Validated synthetic demand planning assumptions."""

from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DemandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=100)
    preference_multiplier: float = Field(gt=0)
    regional_targets: dict[str, float]
    seasonality: dict[str, list[float]]
    mean_order_size: dict[str, float]
    product_mean_order_size: dict[str, float]
    max_requests_per_pair_month: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_parameters(self):
        if set(self.regional_targets) != {"UK", "Europe", "North America"} or any(v <= 0 for v in self.regional_targets.values()) or abs(sum(self.regional_targets.values()) - 1) > 1e-10:
            raise ValueError("regional targets must be positive and sum to one")
        if not self.seasonality or any(len(v) != 12 or any(x < 0 for x in v) or sum(v) <= 0 for v in self.seasonality.values()):
            raise ValueError("seasonality must have twelve nonnegative factors with positive sum")
        if set(self.mean_order_size) != {"manufactured", "resale", "service"}:
            raise ValueError("order sizes must cover each product type")
        if any(v < 1 for v in (*self.mean_order_size.values(), *self.product_mean_order_size.values())):
            raise ValueError("geometric mean order sizes must be at least one")
        return self


def load_demand_config(path: str | Path | None = None) -> DemandConfig:
    data = files("enterprisesim").joinpath("data", "demand.json").read_text(encoding="utf-8") if path is None else Path(path).read_text(encoding="utf-8")
    return DemandConfig.model_validate_json(data)
