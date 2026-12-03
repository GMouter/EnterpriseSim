"""Simple lagged stochastic model. Rates are percentage points per annum."""

import math
from dataclasses import dataclass
from datetime import date

import numpy as np

from enterprisesim.economics.config import ModelConfig, REGIMES, Scenario, Shock
from enterprisesim.economics.definitions import BY_CODE, CODES


@dataclass(frozen=True)
class Month:
    date: date
    regime: str
    values: dict[str, float]
    direct_shocks: dict[str, float]


def months() -> list[date]:
    return [date(year, month, 1) for year in range(2021, 2031) for month in range(1, 13)]


def annual_to_monthly(rate_percent: float) -> float:
    """Effective annual percentage rate to monthly decimal rate."""
    if not math.isfinite(rate_percent) or rate_percent <= -100:
        raise ValueError("annual rate must be finite and greater than -100 percent")
    return math.expm1(math.log1p(rate_percent / 100) / 12)


def shock_value(shock: Shock, when: date) -> float:
    elapsed = (when.year - shock.start.year) * 12 + when.month - shock.start.month
    if elapsed < 0:
        return 0.0
    if elapsed < shock.duration:
        return shock.magnitude
    if shock.recovery == "immediate":
        return 0.0
    return shock.magnitude * shock.persistence ** (elapsed - shock.duration + 1)


def simulate(config: ModelConfig, scenario: Scenario, seed: int) -> list[Month]:
    if seed < 0:
        raise ValueError("seed must be nonnegative")
    rng = np.random.default_rng(seed)
    corr = np.asarray(config.correlation)
    relations = config.relationships
    previous = {code: item.initial for code, item in BY_CODE.items()}
    core = previous.copy()
    regime = "normal"
    result: list[Month] = []
    for when in months():
        # Always draw a transition so scenario overrides preserve paired random streams.
        regime = REGIMES[int(rng.choice(5, p=config.transition[REGIMES.index(regime)]))]
        for override in scenario.regime_overrides:
            if override.start <= when <= override.end:
                regime = override.regime
        z = rng.multivariate_normal(np.zeros(4), corr) * config.innovation_scale
        idio = rng.standard_normal(len(CODES)) * config.innovation_scale
        noise = dict(zip(CODES, idio))
        new: dict[str, float] = {}
        shift = config.regime_gdp_shift[regime]
        for code in ("uk_gdp_growth", "euro_gdp_growth", "us_gdp_growth"):
            target = BY_CODE[code].initial + shift
            new[code] = target + config.gdp_persistence * (core[code] - target) + 0.23 * z[0] + 0.09 * noise[code]
        for code in ("uk_cpi_inflation", "euro_cpi_inflation", "us_cpi_inflation"):
            target = BY_CODE[code].initial
            new[code] = target + config.inflation_persistence * (core[code] - target) + 0.12 * z[1] + 0.04 * noise[code]
        energy = (math.log(previous["electricity_index"] / 100) + math.log(previous["gas_index"] / 100)) / 2
        new["uk_ppi_inflation"] = 2 + config.inflation_persistence * (core["uk_ppi_inflation"] - 2) + relations.ppi_energy * energy + 0.08 * z[1]
        new["uk_wage_inflation"] = 2.5 + 0.85 * (core["uk_wage_inflation"] - 2.5) + relations.wage_cpi * (previous["uk_cpi_inflation"] - 2) + 0.07 * z[1]
        for rate, inflation in (("boe_rate", "uk_cpi_inflation"), ("ecb_rate", "euro_cpi_inflation"), ("fed_rate", "us_cpi_inflation")):
            target = BY_CODE[rate].initial + relations.policy_cpi * (previous[inflation] - 2)
            new[rate] = target + config.rate_persistence * (core[rate] - target) + 0.035 * noise[rate]
        for fx, foreign in (("gbp_eur", "ecb_rate"), ("gbp_usd", "fed_rate")):
            change = relations.fx_rate_differential * (previous["boe_rate"] - previous[foreign]) + 0.01 * z[3] + 0.003 * noise[fx]
            new[fx] = math.exp(math.log(core[fx]) - config.index_reversion * math.log(core[fx] / BY_CODE[fx].initial) + change)
        activity = (previous["uk_gdp_growth"] + previous["euro_gdp_growth"] + previous["us_gdp_growth"]) / 3 - 1.77
        for code in ("electricity_index", "gas_index", "steel_index", "aluminium_index", "electronics_index", "freight_index"):
            change = relations.commodity_activity * activity + relations.commodity_ppi * (previous["uk_ppi_inflation"] - 2) + 0.012 * z[2] + 0.005 * noise[code]
            new[code] = math.exp(math.log(core[code]) - config.index_reversion * math.log(core[code] / 100) + change)
        for code, gdp, rate in (("uk_demand_index", "uk_gdp_growth", "boe_rate"),
                                ("europe_demand_index", "euro_gdp_growth", "ecb_rate"),
                                ("us_demand_index", "us_gdp_growth", "fed_rate")):
            monthly_growth = annual_to_monthly(previous[gdp])
            rate_drag = relations.demand_rate * (previous[rate] - BY_CODE[rate].initial)
            new[code] = math.exp(math.log(core[code]) - relations.demand_reversion * math.log(core[code] / 100)
                                 + relations.demand_gdp * monthly_growth - rate_drag + 0.003 * noise[code])
        direct: dict[str, float] = {}
        for shock in scenario.shocks:
            amount = shock_value(shock, when)
            if amount:
                direct[shock.variable] = direct.get(shock.variable, 0.0) + amount
        values = {}
        for code, value in new.items():
            amount = direct.get(code, 0.0)
            value = value * math.exp(amount) if BY_CODE[code].kind in ("index", "fx") else value + amount
            definition = BY_CODE[code]
            if not math.isfinite(value) or not definition.minimum <= value <= definition.maximum:
                raise ValueError(f"{code} outside valid range at {when}: {value}")
            values[code] = value
        result.append(Month(when, regime, values, direct))
        core, previous = new, values
    return result
