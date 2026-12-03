"""Stable economic series definitions and model ordering."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Definition:
    code: str
    label: str
    unit: str
    kind: str
    minimum: float
    maximum: float
    initial: float


DEFINITIONS = (
    Definition("uk_gdp_growth", "UK real GDP growth", "percent year-on-year", "annual_rate", -50, 50, 1.8),
    Definition("euro_gdp_growth", "Eurozone real GDP growth", "percent year-on-year", "annual_rate", -50, 50, 1.5),
    Definition("us_gdp_growth", "US real GDP growth", "percent year-on-year", "annual_rate", -50, 50, 2.0),
    Definition("uk_cpi_inflation", "UK consumer price inflation", "percent year-on-year", "annual_rate", -30, 50, 2.0),
    Definition("euro_cpi_inflation", "Eurozone consumer price inflation", "percent year-on-year", "annual_rate", -30, 50, 2.0),
    Definition("us_cpi_inflation", "US consumer price inflation", "percent year-on-year", "annual_rate", -30, 50, 2.0),
    Definition("uk_ppi_inflation", "UK producer price inflation", "percent year-on-year", "annual_rate", -50, 100, 2.0),
    Definition("boe_rate", "Bank of England policy rate", "percent per annum", "policy_rate", -5, 30, 2.5),
    Definition("ecb_rate", "ECB policy rate", "percent per annum", "policy_rate", -5, 30, 2.2),
    Definition("fed_rate", "Federal Reserve policy rate", "percent per annum", "policy_rate", -5, 30, 2.8),
    Definition("gbp_eur", "GBP/EUR", "EUR per GBP", "fx", 0.05, 10, 1.17),
    Definition("gbp_usd", "GBP/USD", "USD per GBP", "fx", 0.05, 10, 1.28),
    Definition("electricity_index", "Industrial electricity price", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("gas_index", "Natural gas price", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("steel_index", "Steel price", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("aluminium_index", "Aluminium price", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("electronics_index", "Electronics component price", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("freight_index", "Freight cost", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("uk_wage_inflation", "UK wage inflation", "percent year-on-year", "annual_rate", -30, 50, 2.5),
    Definition("uk_demand_index", "UK industrial demand", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("europe_demand_index", "European industrial demand", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
    Definition("us_demand_index", "US industrial demand", "index, 2021-01 initial = 100", "index", 0.01, 10000, 100),
)

BY_CODE = {definition.code: definition for definition in DEFINITIONS}
CODES = tuple(BY_CODE)
