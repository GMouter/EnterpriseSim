"""Versioned, validated material-planning policy configuration."""

import json
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from enterprisesim.manufacturing.active import digest


class ItemPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    safety_stock_multiplier: Decimal = Field(ge=0, le=10)
    minimum_order_quantity: Decimal = Field(ge=0, decimal_places=6)
    order_increment: Decimal = Field(gt=0, decimal_places=6)


class MRPConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version: str = Field(min_length=1, max_length=40)
    planning_bucket: Literal["week_monday"]
    default_safety_stock_multiplier: Decimal = Field(ge=0, le=10)
    default_minimum_order_quantity: Decimal = Field(ge=0, decimal_places=6)
    default_order_increment: Decimal = Field(gt=0, decimal_places=6)
    critical_material_categories: list[str] = Field(min_length=1)
    item_overrides: dict[str, ItemPolicy] = Field(default_factory=dict)
    critical_material_multiplier: Decimal = Field(ge=0, le=10)
    late_supply_days_threshold: int = Field(ge=0, le=365)
    maximum_horizon_days: int = Field(gt=0, le=730)


def load_mrp_config(path: str | Path | None = None) -> MRPConfig:
    content = (
        files("enterprisesim").joinpath("data", "mrp.json").read_text(encoding="utf-8")
        if path is None else Path(path).read_text(encoding="utf-8")
    )
    return MRPConfig.model_validate_json(content)


def canonical_config(config: MRPConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def config_fingerprint(config: MRPConfig) -> str:
    return digest(canonical_config(config))
