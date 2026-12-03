"""Validated synthetic commercial pricing policy."""

import json
from datetime import date
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Method = Literal["reference", "market", "cost_plus", "pass_through", "target_margin"]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    method: Method
    markup: Decimal = Field(ge=0, le=10)
    pass_through: Decimal = Field(ge=0, le=1)
    target_margin: Decimal = Field(ge=0, lt=1)
    minimum_margin: Decimal = Field(ge=0, lt=1)


class Band(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minimum_quantity: int = Field(ge=1)
    discount: Decimal = Field(ge=0, lt=1)


class Override(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    sku: str
    start: date
    end: date
    adjustment: Decimal = Field(gt=-1, le=10)

    @model_validator(mode="after")
    def dates(self):
        if self.end < self.start:
            raise ValueError("override end precedes start")
        return self


class PricingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=100)
    default_policy: Policy
    product_policies: dict[str, Policy]
    region_adjustments: dict[str, Decimal]
    customer_discounts: dict[str, Decimal]
    volume_bands: list[Band]
    maximum_discount: Decimal = Field(ge=0, lt=1)
    overrides: list[Override]
    local_reference_prices: dict[str, dict[str, Decimal]]
    market_index: Literal["freight_index", "steel_index", "electronics_index"]

    @model_validator(mode="after")
    def validate_policy(self):
        if set(self.region_adjustments) != {"UK", "Europe", "North America"} or any(v <= -1 for v in self.region_adjustments.values()):
            raise ValueError("region adjustments must cover all regions and exceed -100%")
        if any(v < 0 or v >= 1 for v in self.customer_discounts.values()):
            raise ValueError("customer discounts must be in [0,1)")
        if any(v > self.maximum_discount for v in self.customer_discounts.values()) or any(b.discount > self.maximum_discount for b in self.volume_bands):
            raise ValueError("discount exceeds maximum")
        if [b.minimum_quantity for b in self.volume_bands] != sorted({b.minimum_quantity for b in self.volume_bands}):
            raise ValueError("volume bands must be unique and ordered")
        for i, a in enumerate(self.overrides):
            if any(a.sku == b.sku and a.start <= b.end and b.start <= a.end for b in self.overrides[i + 1:]):
                raise ValueError("overlapping management overrides")
        for prices in self.local_reference_prices.values():
            if not set(prices) <= {"EUR", "USD"} or any(not v.is_finite() or v <= 0 or v.as_tuple().exponent < -2 for v in prices.values()):
                raise ValueError("local references require positive EUR/USD amounts in minor units")
        return self


def load_pricing_config(path: str | Path | None = None) -> PricingConfig:
    content = files("enterprisesim").joinpath("data", "pricing.json").read_text(encoding="utf-8") if path is None else Path(path).read_text(encoding="utf-8")
    return PricingConfig.model_validate_json(content)


def config_json(config: PricingConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
