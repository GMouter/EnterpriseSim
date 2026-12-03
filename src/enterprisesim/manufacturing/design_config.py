"""Validated non-activating design alternatives."""

import json
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    centre: Literal["WC1", "WC2", "WC3"]
    machine_hours: float = Field(ge=0)
    labour_hours: float = Field(ge=0)
    setup_hours: float = Field(ge=0)
    yield_fraction: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def positive_time(self):
        if self.machine_hours == 0 and self.labour_hours == 0:
            raise ValueError("operation needs machine or labour time")
        return self


class Design(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    description: str = Field(min_length=1)
    mode: Literal["original", "alternative", "hybrid"]
    centres: dict[str, int]
    routes: dict[str, list[Operation]]
    outsourced_cost_per_unit: float = Field(ge=0)
    outsourced_centres: list[Literal["WC1", "WC2", "WC3"]] = Field(default_factory=list)


class DesignConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=50)
    working_weeks: float = Field(gt=0, le=52)
    practical_utilisation: float = Field(gt=0, le=1)
    division_min_fraction: float = Field(ge=0, le=1)
    division_max_fraction: float = Field(ge=1)
    machine_replacement_gbp: float = Field(gt=0)
    designs: dict[str, Design]

    @model_validator(mode="before")
    @classmethod
    def legacy_hybrid_route(cls, data):
        if isinstance(data, dict) and data.get("version") == "2026-11-25.1":
            designs = data.get("designs")
            if isinstance(designs, dict) and isinstance(designs.get("hybrid"), dict):
                hybrid = designs["hybrid"]
                if "outsourced_centres" not in hybrid:
                    data = {**data, "designs": {**designs, "hybrid": {**hybrid, "outsourced_centres": ["WC1"]}}}
        return data

    @model_validator(mode="after")
    def valid_designs(self):
        if set(self.designs) != {"original", "revised", "hybrid"}:
            raise ValueError("original, revised and hybrid designs are required")
        if [self.designs[n].mode for n in ("original", "revised", "hybrid")] != ["original", "alternative", "hybrid"]:
            raise ValueError("design modes must match their names")
        expected = {f"{site}-WC{n}" for site in ("A", "B") for n in range(1, 4)}
        for name in ("revised", "hybrid"):
            if set(self.designs[name].centres) != expected or any(n <= 0 for n in self.designs[name].centres.values()):
                raise ValueError("alternative designs require positive machine counts for all centres")
        if not self.designs["revised"].routes:
            raise ValueError("revised routes are required")
        if any(not operations for operations in self.designs["revised"].routes.values()):
            raise ValueError("each revised route must contain an operation")
        if self.designs["hybrid"].routes:
            raise ValueError("hybrid derives routes from revised design")
        for name, design in self.designs.items():
            if len(set(design.outsourced_centres)) != len(design.outsourced_centres):
                raise ValueError("outsourced centres must be unique")
            if name != "hybrid" and design.outsourced_centres:
                raise ValueError("only hybrid may outsource operations")
        if not self.designs["hybrid"].outsourced_centres or self.designs["hybrid"].outsourced_cost_per_unit <= 0:
            raise ValueError("hybrid requires outsourced centres and a positive unit cost")
        return self


def load_design_config(path: str | Path | None = None) -> DesignConfig:
    content = (files("enterprisesim").joinpath("data", "manufacturing_designs.json").read_text(encoding="utf-8")
               if path is None else Path(path).read_text(encoding="utf-8"))
    return DesignConfig.model_validate(json.loads(content))
