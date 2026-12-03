"""Validated, versioned credit policy and synthetic exposure assumptions."""

import json
from datetime import date
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CustomerOverrideConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    customer_code: str = Field(min_length=1)
    effective_from: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    effective_to: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    credit_limit_gbp: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    risk_classification: Literal["low", "medium", "high"] | None = None
    restricted: bool | None = None

    @model_validator(mode="after")
    def valid_dates_and_values(self):
        try:
            date.fromisoformat(self.effective_from)
            if self.effective_to:
                date.fromisoformat(self.effective_to)
        except ValueError as exc:
            raise ValueError("customer override dates must be valid ISO dates") from exc
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("customer override end date precedes its start date")
        if self.credit_limit_gbp is None and self.risk_classification is None and self.restricted is None:
            raise ValueError("customer override must change at least one credit assumption")
        return self


class RiskRule(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    credit_limit_multiplier: Decimal = Field(gt=0, le=5, decimal_places=4)
    max_utilisation: Decimal = Field(gt=0, le=1, decimal_places=4)
    max_overdue_ratio: Decimal = Field(ge=0, le=1, decimal_places=4)
    max_overdue_invoice_age_days: int = Field(ge=0, le=3650, strict=True)
    high_risk_action: Literal["allow", "hold", "reject"] = "allow"
    manual_review_threshold_gbp: Decimal | None = Field(default=None, ge=0, decimal_places=2)


class CreditPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=40)
    version: str = Field(min_length=1, max_length=100)
    customer_limit_multiplier: Decimal = Field(gt=0, le=5, decimal_places=4)
    risk_rules: dict[Literal["low", "medium", "high"], RiskRule]
    customer_overrides: list[CustomerOverrideConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_rules(self):
        if set(self.risk_rules) != {"low", "medium", "high"}:
            raise ValueError("credit policy must define low, medium and high risk rules")
        keys = [(item.customer_code, item.effective_from) for item in self.customer_overrides]
        if len(set(keys)) != len(keys):
            raise ValueError("credit customer overrides must have unique customer and start dates")
        return self


class CreditConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1)
    maximum_snapshot_age_days: int = Field(ge=1, le=3650, strict=True)
    synthetic_max_overdue_days_by_profile: dict[Literal["healthy", "normal", "distressed"], int]
    policies: dict[str, CreditPolicy]

    @model_validator(mode="after")
    def validate_policy_names(self):
        required = {"conservative", "balanced", "growth"}
        if not required.issubset(self.policies):
            raise ValueError("conservative, balanced and growth credit policies are required")
        if set(self.synthetic_max_overdue_days_by_profile) != {"healthy", "normal", "distressed"}:
            raise ValueError("healthy, normal and distressed synthetic ageing assumptions are required")
        for key, policy in self.policies.items():
            if policy.name != key:
                raise ValueError(f"credit policy key and name differ: {key}")
        return self


def load_credit_config(path: str | Path | None = None) -> CreditConfig:
    content = (files("enterprisesim").joinpath("data", "credit_policies.json").read_text(encoding="utf-8")
               if path is None else Path(path).read_text(encoding="utf-8"))
    return CreditConfig.model_validate(json.loads(content, parse_float=Decimal))


def policy_fingerprint(policy: CreditPolicy) -> str:
    from enterprisesim.manufacturing.active import digest

    return digest(policy.model_dump_json(exclude_none=False))
