"""Paired scenario diagnostics across independent, reproducible seeds."""

from datetime import date

import numpy as np

from enterprisesim.economics.config import ModelConfig
from enterprisesim.economics.simulation import simulate


def _distribution(values: list[float]) -> dict[str, float]:
    data = np.asarray(values, dtype=float)
    return {
        "mean": float(np.mean(data)),
        "std": float(np.std(data, ddof=1)),
        "min": float(np.min(data)),
        "p05": float(np.quantile(data, 0.05)),
        "median": float(np.median(data)),
        "p95": float(np.quantile(data, 0.95)),
        "max": float(np.max(data)),
    }


def ensemble_diagnostics(
    config: ModelConfig,
    *,
    start_seed: int = 0,
    count: int = 100,
    start: date = date(2026, 1, 1),
    end: date = date(2027, 12, 1),
) -> dict[str, object]:
    """Compare per-seed period means using paired random numbers."""
    if start_seed < 0 or count < 2:
        raise ValueError("start_seed must be nonnegative and count must be at least two")
    if start.day != 1 or end.day != 1 or not date(2021, 1, 1) <= start <= end <= date(2030, 12, 1):
        raise ValueError("ensemble period must use monthly dates within 2021-2030")
    scenarios = ("baseline", "severe_recession", "energy_crisis")
    if any(name not in config.scenarios for name in scenarios):
        raise ValueError("baseline, severe_recession and energy_crisis scenarios are required")
    results: dict[str, list[float]] = {
        "baseline_uk_gdp_growth": [],
        "baseline_uk_demand_index": [],
        "recession_uk_demand_difference": [],
        "energy_uk_ppi_difference": [],
    }
    for seed in range(start_seed, start_seed + count):
        paths = {
            name: [row for row in simulate(config, config.scenarios[name], seed) if start <= row.date <= end]
            for name in scenarios
        }

        def average(name: str, code: str) -> float:
            return float(np.mean([row.values[code] for row in paths[name]]))

        baseline_gdp = average("baseline", "uk_gdp_growth")
        baseline_demand = average("baseline", "uk_demand_index")
        baseline_ppi = average("baseline", "uk_ppi_inflation")
        results["baseline_uk_gdp_growth"].append(baseline_gdp)
        results["baseline_uk_demand_index"].append(baseline_demand)
        results["recession_uk_demand_difference"].append(
            average("severe_recession", "uk_demand_index") - baseline_demand
        )
        results["energy_uk_ppi_difference"].append(
            average("energy_crisis", "uk_ppi_inflation") - baseline_ppi
        )
    return {
        "start_seed": start_seed,
        "count": count,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "distributions": {key: _distribution(values) for key, values in results.items()},
    }
