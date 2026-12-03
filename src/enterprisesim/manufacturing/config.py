"""Validated explicit planning assumptions."""

import json
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FactoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    placeholder: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=1, max_length=10)
    location: str = Field(min_length=1, max_length=100)
    employees: int = Field(gt=0)


class ManufacturingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    seed: int = Field(ge=0, le=2147483647, strict=True)
    factories: list[FactoryConfig]
    customers: int = Field(ge=3, le=10000)
    suppliers: int = Field(ge=2, le=10000)
    regional_weights: dict[str, float]
    annual_working_days: int = Field(ge=1, le=366)
    maintenance_fraction: float = Field(ge=0, lt=1)
    employer_fraction: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_structure(self) -> "ManufacturingConfig":
        if len(self.factories) != 2 or {f.code for f in self.factories} != {"A", "B"}:
            raise ValueError("two unique factories A and B are required")
        if len({f.placeholder for f in self.factories}) != 2 or sum(f.employees for f in self.factories) != 350:
            raise ValueError("distinct existing facilities with total 350 employees are required")
        if set(self.regional_weights) != {"UK", "Europe", "North America"}:
            raise ValueError("UK, Europe, North America weights are required")
        if any(value <= 0 for value in self.regional_weights.values()) or abs(sum(self.regional_weights.values()) - 1) > 1e-10:
            raise ValueError("regional weights must be positive and sum to one")
        return self


def load_manufacturing_config(path: str | Path | None = None) -> ManufacturingConfig:
    content = (files("enterprisesim").joinpath("data", "manufacturing.json").read_text(encoding="utf-8")
               if path is None else Path(path).read_text(encoding="utf-8"))
    return ManufacturingConfig.model_validate(json.loads(content))
