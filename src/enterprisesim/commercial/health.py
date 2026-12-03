"""Non-destructive hypothetical opening receivable health comparisons."""

import json
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.receivables import opening_control, reconcile_opening
from enterprisesim.manufacturing.models import CustomerProfile
from enterprisesim.models import Company, Customer


class HealthProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    current: Decimal = Field(ge=0, le=1)
    overdue_1_30: Decimal = Field(ge=0, le=1)
    overdue_31_plus: Decimal = Field(ge=0, le=1)
    exposure_weight: Literal["credit_limit", "demand"]

    @model_validator(mode="after")
    def check_sum(self):
        if self.current + self.overdue_1_30 + self.overdue_31_plus != 1:
            raise ValueError("age fractions must sum to one")
        return self


class HealthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1)
    profiles: dict[str, HealthProfile]

    @model_validator(mode="after")
    def check_profiles(self):
        if set(self.profiles) != {"healthy", "normal", "distressed"}:
            raise ValueError("healthy, normal and distressed profiles are required")
        return self


def load_health_config(path: str | Path | None = None) -> HealthConfig:
    content = (files("enterprisesim").joinpath("data", "receivables_health.json").read_text(encoding="utf-8")
               if path is None else Path(path).read_text(encoding="utf-8"))
    return HealthConfig.model_validate(json.loads(content, parse_float=Decimal))


def preview_health(session: Session, company_name: str, config: HealthConfig) -> dict:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    control = opening_control(session, company.id)
    profiles = session.scalars(select(CustomerProfile).join(Customer, Customer.id == CustomerProfile.customer_id)
                               .where(Customer.company_id == company.id).order_by(CustomerProfile.code)).all()
    if not profiles:
        raise ValueError("no customer profiles found")
    from enterprisesim.commercial.models import OpeningReceivable
    records = session.scalars(select(OpeningReceivable).where(OpeningReceivable.company_id == company.id)).all()
    from datetime import date
    overdue = sum((r.carrying_gbp for r in records if r.due_date < date(2021, 1, 1)), Decimal(0))
    reference = reconcile_opening(session, company_name)
    reference["overdue_gbp"] = str(overdue)
    reference["over_limit_customers"] = sum(
        r.carrying_gbp > next(p.credit_limit for p in profiles if p.customer_id == r.customer_id) for r in records)
    output = {"version": config.version, "reference": reference, "profiles": {}}
    for name, profile in config.profiles.items():
        weights = [p.credit_limit if profile.exposure_weight == "credit_limit" else p.demand_weight for p in profiles]
        total = sum(weights, Decimal(0))
        if total <= 0:
            raise ValueError("exposure weights must be positive")
        exact_pence = [control * 100 * weight / total for weight in weights]
        allocations = [int(x) for x in exact_pence]
        remainder = int(control * 100) - sum(allocations)
        order = sorted(range(len(profiles)), key=lambda i: (-(exact_pence[i] - allocations[i]), profiles[i].code))
        for i in order[:remainder]:
            allocations[i] += 1
        overdue_31 = (control * profile.overdue_31_plus).quantize(Decimal(".01"))
        overdue_1 = (control * profile.overdue_1_30).quantize(Decimal(".01"))
        current = control - overdue_31 - overdue_1
        output["profiles"][name] = {
            "control_gbp": str(control), "allocated_gbp": str(Decimal(sum(allocations)) / 100),
            "current_gbp": str(current), "overdue_1_30_gbp": str(overdue_1),
            "overdue_31_plus_gbp": str(overdue_31),
            "over_limit_customers": sum(Decimal(value) / 100 > p.credit_limit for value, p in zip(allocations, profiles)),
            "exposure_weight": profile.exposure_weight,
            "status": "aggregate preview only; not posted or saved",
        }
    return output
