"""Validated resource calendars, scheduling policies and scenario overrides."""

import json
from datetime import datetime
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DowntimeWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_code: str = Field(min_length=1, max_length=40)
    start: datetime
    end: datetime
    reason: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def valid_window(self) -> "DowntimeWindow":
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise ValueError("downtime timestamps must use timezone-naive local plant time")
        if self.end <= self.start:
            raise ValueError("downtime end must follow its start")
        return self


class SchedulingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version: str = Field(min_length=1, max_length=40)
    granularity_minutes: Literal[60]
    shift_start_hour: int = Field(ge=0, le=23)
    working_weekdays: list[int] = Field(min_length=1, max_length=7)
    external_lead_days: int = Field(ge=0, le=365, strict=True)
    maximum_horizon_days: int = Field(gt=0, le=730, strict=True)
    downtime_windows: list[DowntimeWindow] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_weekdays_and_downtime(self) -> "SchedulingConfig":
        if len(set(self.working_weekdays)) != len(self.working_weekdays):
            raise ValueError("working weekdays must be unique")
        if any(day < 0 or day > 6 for day in self.working_weekdays):
            raise ValueError("working weekdays use Python weekday values 0 through 6")
        for index, window in enumerate(self.downtime_windows):
            for other in self.downtime_windows[index + 1:]:
                if (
                    window.resource_code == other.resource_code
                    and window.start < other.end and other.start < window.end
                ):
                    raise ValueError("downtime windows for one resource cannot overlap")
        return self


class CapacityOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    additional_machines: dict[str, int] = Field(default_factory=dict)
    additional_labour_hours_per_week_by_facility: dict[str, Decimal] = Field(default_factory=dict)
    machine_availability_multiplier: Decimal = Field(default=Decimal(1), gt=0, le=1)

    @model_validator(mode="after")
    def valid_overrides(self) -> "CapacityOverrides":
        if any(value < 0 for value in self.additional_machines.values()):
            raise ValueError("additional machine counts cannot be negative")
        if any(value < 0 for value in self.additional_labour_hours_per_week_by_facility.values()):
            raise ValueError("additional labour hours cannot be negative")
        return self


def load_scheduling_config(path: str | Path | None = None) -> SchedulingConfig:
    content = (
        files("enterprisesim").joinpath("data", "scheduling.json").read_text(encoding="utf-8")
        if path is None else Path(path).read_text(encoding="utf-8")
    )
    return SchedulingConfig.model_validate(json.loads(content))


def canonical_config(config: SchedulingConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def policy_fingerprint(config: SchedulingConfig, policy: str, overrides: CapacityOverrides) -> str:
    import hashlib

    payload = {
        "config": config.model_dump(mode="json"),
        "policy": policy,
        "capacity_overrides": overrides.model_dump(mode="json"),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
