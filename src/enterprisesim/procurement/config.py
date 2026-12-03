"""Validated, versioned purchasing and supplier-selection assumptions."""

import json
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Rate = Annotated[Decimal, Field(ge=0, le=1, max_digits=9, decimal_places=6)]


class SelectionWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    landed_cost: Rate
    lead_time: Rate
    delivery_reliability: Rate
    quality_performance: Rate
    diversification: Rate

    @model_validator(mode="after")
    def weights_sum_to_one(self) -> "SelectionWeights":
        if sum(self.model_dump().values(), Decimal(0)) != Decimal(1):
            raise ValueError("supplier selection weights must sum to exactly 1")
        return self


class ProcurementConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1, max_length=40)
    random_seed: int = Field(ge=0, le=2_147_483_647, strict=True)
    reference_price_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    price_index_base: Decimal = Field(gt=0, allow_inf_nan=False)
    minimum_supplier_price_factor: Decimal = Field(gt=0, le=2, allow_inf_nan=False)
    maximum_supplier_price_factor: Decimal = Field(gt=0, le=2, allow_inf_nan=False)
    supplier_price_adjustment_min: Decimal = Field(ge=-1, le=2, allow_inf_nan=False)
    supplier_price_adjustment_max: Decimal = Field(ge=-1, le=2, allow_inf_nan=False)
    max_lead_variability_days: int = Field(ge=0, le=365, strict=True)
    capacity_multiplier_min: Decimal = Field(gt=0, allow_inf_nan=False)
    capacity_multiplier_max: Decimal = Field(gt=0, allow_inf_nan=False)
    freight_fraction_min: Decimal = Field(ge=0, le=1, allow_inf_nan=False)
    freight_fraction_max: Decimal = Field(ge=0, le=1, allow_inf_nan=False)
    selection_policies: dict[str, SelectionWeights]

    @model_validator(mode="after")
    def validate_ranges(self) -> "ProcurementConfig":
        if self.minimum_supplier_price_factor > self.maximum_supplier_price_factor:
            raise ValueError("supplier price factor range is inverted")
        if self.supplier_price_adjustment_min > self.supplier_price_adjustment_max:
            raise ValueError("supplier price adjustment range is inverted")
        if self.capacity_multiplier_min > self.capacity_multiplier_max:
            raise ValueError("supplier capacity range is inverted")
        if self.freight_fraction_min > self.freight_fraction_max:
            raise ValueError("freight range is inverted")
        required = {"cost-focused", "balanced", "resilience-focused"}
        if not required <= self.selection_policies.keys():
            raise ValueError("all illustrative supplier-selection policies are required")
        return self


def load_procurement_config(path: str | Path | None = None) -> ProcurementConfig:
    if path is None:
        content = files("enterprisesim").joinpath("data", "procurement.json").read_text(encoding="utf-8")
    else:
        content = Path(path).read_text(encoding="utf-8")
    return ProcurementConfig.model_validate(json.loads(content, parse_float=Decimal))


def policy_json(config: ProcurementConfig, policy: str) -> str:
    try:
        weights = config.selection_policies[policy]
    except KeyError as exc:
        raise ValueError(f"unknown supplier selection policy: {policy}") from exc
    return json.dumps(
        {
            "version": config.version,
            "assumptions": config.model_dump(mode="json"),
            "policy": policy,
            "weights": {key: str(value) for key, value in weights.model_dump().items()},
        },
        sort_keys=True,
        separators=(",", ":"),
    )
