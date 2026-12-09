"""Validated production release policy and material quantity conventions."""

import json
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version: str = Field(min_length=1, max_length=40)
    release_policy: Literal[
        "earliest_planned_start", "earliest_customer_due_date", "commercial_priority",
    ]
    release_window_days: int = Field(ge=0, le=90)
    countable_unit: str = Field(min_length=1, max_length=20)
    default_fractional_quantity_scale: int = Field(ge=1, le=6)
    physical_location_types: list[str] = Field(min_length=1)
    non_inventory_categories: list[str]


def load_execution_config(path: str | Path | None = None) -> ExecutionConfig:
    content = (
        files("enterprisesim").joinpath("data", "execution.json").read_text(encoding="utf-8")
        if path is None else Path(path).read_text(encoding="utf-8")
    )
    return ExecutionConfig.model_validate_json(content)


def canonical_execution_config(config: ExecutionConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
