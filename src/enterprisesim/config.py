"""Validated company inputs, expressed in pounds rather than millions."""

import json
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterprisesim.chart import CHART

Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2, allow_inf_nan=False)]
Margin = Annotated[Decimal, Field(ge=0, le=1, decimal_places=6, allow_inf_nan=False)]


class DivisionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    annual_revenue_target: Money


class CompanyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    headquarters: str = Field(min_length=1)
    industry: str = Field(min_length=1)
    annual_revenue_target: Money
    employee_count: int = Field(gt=0, strict=True)
    facility_count: int = Field(gt=0, strict=True)
    reporting_currency: str = Field(pattern=r"^[A-Z]{3}$")
    transaction_currencies: list[str] = Field(min_length=1)
    gross_margin_target: Margin
    ebitda_margin_target: Margin
    historical_start: int = Field(ge=1900, le=9998, strict=True)
    historical_end: int = Field(ge=1900, le=9998, strict=True)
    forecast_start: int = Field(ge=1900, le=9998, strict=True)
    forecast_end: int = Field(ge=1900, le=9998, strict=True)
    random_seed: int = Field(ge=0, le=2147483647, strict=True)
    divisions: list[DivisionConfig] = Field(min_length=1)
    opening_balances: dict[str, Money]

    @model_validator(mode="after")
    def validate_company(self) -> "CompanyConfig":
        currencies = self.transaction_currencies
        if any(len(c) != 3 or not c.isascii() or not c.isalpha() or not c.isupper() for c in currencies):
            raise ValueError("transaction currencies must be uppercase ISO-style three-letter codes")
        if len(set(currencies)) != len(currencies) or self.reporting_currency not in currencies:
            raise ValueError("transaction currencies must be unique and include the reporting currency")
        if len({d.name for d in self.divisions}) != len(self.divisions):
            raise ValueError("division names must be unique")
        if sum((d.annual_revenue_target for d in self.divisions), Decimal(0)) != self.annual_revenue_target:
            raise ValueError("division targets must sum to the company revenue target")
        if not (self.historical_start <= self.historical_end < self.forecast_start <= self.forecast_end):
            raise ValueError("historical and forecast periods must be ordered and non-overlapping")
        if not self.opening_balances:
            raise ValueError("opening balances cannot be empty")
        chart = {code: (classification, normal) for code, _, classification, normal in CHART}
        if any(code not in chart or chart[code][0] not in {"asset", "liability", "equity"}
               or (chart[code][0] == "asset" and chart[code][1] != "debit")
               for code in self.opening_balances):
            raise ValueError("opening balances must use supported balance sheet accounts")
        debits = sum((amount for code, amount in self.opening_balances.items() if chart[code][1] == "debit"), Decimal(0))
        credits = sum((amount for code, amount in self.opening_balances.items() if chart[code][1] == "credit"), Decimal(0))
        if debits != credits or debits == 0:
            raise ValueError("opening assets must equal liabilities plus equity and be nonzero")
        return self


def load_config(path: str | Path | None = None) -> CompanyConfig:
    if path is None:
        content = files("enterprisesim").joinpath("data", "company.json").read_text(encoding="utf-8")
    else:
        content = Path(path).read_text(encoding="utf-8")
    return CompanyConfig.model_validate(json.loads(content, parse_float=Decimal))
