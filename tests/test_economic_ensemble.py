from datetime import date

import pytest

from enterprisesim.cli import main
from enterprisesim.economics.config import load_economic_config
from enterprisesim.economics.ensemble import ensemble_diagnostics
from enterprisesim.economics.simulation import simulate


def test_paired_runs_are_independent_and_repeatable():
    config = load_economic_config()
    baseline = simulate(config, config.scenarios["baseline"], 13)
    scenario = simulate(config, config.scenarios["energy_crisis"], 13)
    assert baseline[:60] == scenario[:60]
    original = scenario[0].values["uk_gdp_growth"]
    baseline[0].values["uk_gdp_growth"] = 123
    assert scenario[0].values["uk_gdp_growth"] == original
    assert simulate(config, config.scenarios["baseline"], 13)[0].values["uk_gdp_growth"] == original


def test_ensemble_is_reproducible_and_paired():
    config = load_economic_config()
    result = ensemble_diagnostics(config, count=3)
    assert result == ensemble_diagnostics(config, count=3)
    distribution = result["distributions"]
    assert distribution["energy_uk_ppi_difference"]["mean"] > 0
    with pytest.raises(ValueError):
        ensemble_diagnostics(config, count=1)
    with pytest.raises(ValueError):
        ensemble_diagnostics(config, count=2, start=date(2026, 1, 2))


def test_ensemble_cli(capsys):
    assert main(["economic-ensemble", "--count", "2"]) == 0
    assert '"energy_uk_ppi_difference"' in capsys.readouterr().out
