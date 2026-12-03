"""Validated commercial-event assumptions and explicit event inputs."""

import json
from datetime import date
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CommercialEventType = Literal[
    "customer_acquisition",
    "customer_loss",
    "customer_expansion",
    "customer_contraction",
    "major_contract_award",
    "contract_cancellation",
    "credit_deterioration",
    "customer_insolvency",
    "competitive_pressure",
    "relationship_improvement",
]

EVENT_TYPES = (
    "customer_acquisition",
    "customer_loss",
    "customer_expansion",
    "customer_contraction",
    "major_contract_award",
    "contract_cancellation",
    "credit_deterioration",
    "customer_insolvency",
    "competitive_pressure",
    "relationship_improvement",
)


class EventRange(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    minimum: Decimal = Field(ge=0, decimal_places=4)
    maximum: Decimal = Field(ge=0, decimal_places=4)

    @model_validator(mode="after")
    def valid_order(self):
        if self.maximum < self.minimum:
            raise ValueError("event range maximum must be at least its minimum")
        return self


class CommercialEventConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=100)
    events_per_customer_month: Decimal = Field(ge=0, le=1, decimal_places=6)
    maximum_events: int = Field(ge=0, le=10000, strict=True)
    event_weights: dict[CommercialEventType, Decimal]
    magnitudes: dict[CommercialEventType, EventRange]
    durations_days: dict[CommercialEventType, EventRange]
    contract_monthly_quantity: EventRange

    @model_validator(mode="after")
    def complete_event_assumptions(self):
        expected = set(EVENT_TYPES)
        if set(self.event_weights) != expected or set(self.magnitudes) != expected or set(self.durations_days) != expected:
            raise ValueError("event weights, magnitudes and durations must cover every event type")
        if any(value < 0 for value in self.event_weights.values()) or sum(self.event_weights.values()) <= 0:
            raise ValueError("event weights must be nonnegative with a positive total")
        if any(bounds.maximum > 3650 for bounds in self.durations_days.values()):
            raise ValueError("event durations cannot exceed ten years")
        return self


class InjectedCommercialEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    event_id: str = Field(min_length=1, max_length=100)
    event_type: CommercialEventType
    customer_code: str | None = Field(default=None, min_length=1, max_length=20)
    product_sku: str | None = Field(default=None, min_length=1, max_length=20)
    region: str | None = Field(default=None, min_length=1, max_length=30)
    effective_date: date
    end_date: date | None = None
    severity: Decimal = Field(default=Decimal("0.1000"), ge=0, le=1, decimal_places=4)
    parameters: dict[str, str | int | float] = Field(default_factory=dict)
    reason_code: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_target_and_duration(self):
        customer_events = {
            "customer_acquisition", "customer_loss", "customer_expansion",
            "customer_contraction", "major_contract_award", "contract_cancellation",
            "credit_deterioration", "customer_insolvency", "relationship_improvement",
        }
        if self.event_type in customer_events and not self.customer_code:
            raise ValueError(f"{self.event_type} requires a customer_code")
        if self.event_type == "competitive_pressure" and (
            (self.customer_code is None) == (self.region is None)
        ):
            raise ValueError("competitive_pressure requires exactly one of customer_code or region")
        if self.event_type in {"major_contract_award", "contract_cancellation"} and not self.product_sku:
            raise ValueError(f"{self.event_type} requires a product_sku")
        if self.event_type == "contract_cancellation" and "contract_event_id" not in self.parameters:
            raise ValueError("contract_cancellation requires a contract_event_id parameter")
        if self.end_date is not None and self.end_date < self.effective_date:
            raise ValueError("event end_date precedes its effective_date")
        temporary = {
            "customer_expansion", "customer_contraction", "major_contract_award",
            "competitive_pressure", "relationship_improvement",
        }
        if self.end_date is not None and self.event_type not in temporary:
            raise ValueError(f"{self.event_type} is a persistent event and cannot have an end_date")
        if self.event_type == "major_contract_award":
            quantity = self.parameters.get("monthly_quantity")
            if not isinstance(quantity, (int, float)) or isinstance(quantity, bool) or quantity <= 0:
                raise ValueError("major_contract_award requires positive monthly_quantity")
        return self


def load_commercial_event_config(path: str | Path | None = None) -> CommercialEventConfig:
    content = (
        files("enterprisesim").joinpath("data", "commercial_events.json").read_text(encoding="utf-8")
        if path is None else Path(path).read_text(encoding="utf-8")
    )
    return CommercialEventConfig.model_validate(json.loads(content, parse_float=Decimal))
