import csv
import json
import math
from datetime import date

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.cli import main
from enterprisesim.economics.config import ModelConfig, Scenario, Shock, load_economic_config
from enterprisesim.economics.definitions import BY_CODE, CODES
from enterprisesim.economics.historical import import_history
from enterprisesim.economics.models import EconomicObservation
from enterprisesim.economics.simulation import annual_to_monthly, months, shock_value, simulate
from enterprisesim.economics.store import conditions_at, dataset, diagnostics, save_simulation


def test_configuration_and_invalid_matrices():
    config = load_economic_config()
    assert len(config.scenarios) == 8
    data = config.model_dump()
    data["correlation"] = [[1, 2, 0, 0], [2, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    with pytest.raises(ValidationError, match="positive semidefinite"):
        ModelConfig.model_validate(data)
    data = config.model_dump()
    data["transition"][0][0] = 0.99
    with pytest.raises(ValidationError, match="row-stochastic"):
        ModelConfig.model_validate(data)


def test_calendar_and_rate_transform():
    assert len(months()) == 120
    assert months()[0] == date(2021, 1, 1) and months()[-1] == date(2030, 12, 1)
    assert (1 + annual_to_monthly(12)) ** 12 == pytest.approx(1.12)
    assert annual_to_monthly(-2) < 0
    with pytest.raises(ValueError):
        annual_to_monthly(-100)


def test_reproducibility_independence_positive_values():
    cfg = load_economic_config()
    path = simulate(cfg, cfg.scenarios["baseline"], 42)
    assert path == simulate(cfg, cfg.scenarios["baseline"], 42)
    assert path != simulate(cfg, cfg.scenarios["baseline"], 43)
    for row in path:
        assert set(row.values) == set(CODES)
        assert all(row.values[code] > 0 for code in CODES if BY_CODE[code].kind in {"fx", "index"})


def test_shock_timing_recovery_and_scenario_isolation():
    shock = Shock(variable="gas_index", start=date(2026, 1, 1), magnitude=.5, duration=2, persistence=.5)
    assert [shock_value(shock, date(2025, 12, 1)), shock_value(shock, date(2026, 1, 1)),
            shock_value(shock, date(2026, 2, 1)), shock_value(shock, date(2026, 3, 1))] == [0, .5, .5, .25]
    cfg = load_economic_config()
    base = simulate(cfg, cfg.scenarios["baseline"], 42)
    crisis = simulate(cfg, cfg.scenarios["energy_crisis"], 42)
    assert base[:60] == crisis[:60]
    assert crisis[60].values["gas_index"] / base[60].values["gas_index"] == pytest.approx(math.exp(.5))
    assert crisis[60].values["uk_ppi_inflation"] == base[60].values["uk_ppi_inflation"]
    assert crisis[61].values["uk_ppi_inflation"] > base[61].values["uk_ppi_inflation"]


def test_relationships_over_multiple_seeds():
    cfg = load_economic_config()
    demand = []
    ppi = []
    for seed in range(8):
        base = simulate(cfg, cfg.scenarios["baseline"], seed)
        rec = simulate(cfg, cfg.scenarios["severe_recession"], seed)
        energy = simulate(cfg, cfg.scenarios["energy_crisis"], seed)
        demand.append(np.mean([rec[i].values["uk_demand_index"] - base[i].values["uk_demand_index"] for i in range(61, 78)]))
        ppi.append(np.mean([energy[i].values["uk_ppi_inflation"] - base[i].values["uk_ppi_inflation"] for i in range(61, 78)]))
    assert np.mean(demand) < 0
    assert np.mean(ppi) > 0


def test_lagged_inflation_rate_wage_and_fx_links():
    cfg = load_economic_config().model_copy(update={"innovation_scale": 0.0})
    base = simulate(cfg, cfg.scenarios["baseline"], 9)
    inflation = Scenario(description="inflation", shocks=[
        Shock(variable="uk_cpi_inflation", start=date(2026, 1, 1), magnitude=3, duration=12, persistence=.5)])
    higher = simulate(cfg, inflation, 9)
    assert higher[60].values["boe_rate"] == base[60].values["boe_rate"]
    assert higher[61].values["boe_rate"] > base[61].values["boe_rate"]
    assert higher[61].values["uk_wage_inflation"] > base[61].values["uk_wage_inflation"]
    assert higher[62].values["gbp_eur"] > base[62].values["gbp_eur"]
    assert higher[62].values["uk_demand_index"] < base[62].values["uk_demand_index"]


def test_database_interface_export_and_isolation(engine, tmp_path):
    cfg = load_economic_config()
    with Session(engine) as session:
        save_simulation(session, cfg, "baseline", "one", 42)
    with Session(engine) as session:
        save_simulation(session, cfg, "baseline", "two", 42)
    with Session(engine) as session:
        one = dataset(session, "one")
        two = dataset(session, "two")
        pd.testing.assert_frame_equal(one, two)
        assert len(one) == 120
        assert conditions_at(session, "one", date(2021, 1, 1))["values"]["gbp_eur"] == one.loc[0, "gbp_eur"]
        report = diagnostics(session, "one")
        assert report["months"] == 120 and report["missing_months"] == 0
        assert report["reproducible"] is True
        assert all(value == 0 for value in report["missing_observations"].values())
        assert "level_correlations" in report and "change_correlations" in report
        rows = session.scalars(select(EconomicObservation).where(EconomicObservation.month == date(2026, 1, 1))).all()
        assert all(row.classification == "forecast_scenario" for row in rows)
        output = tmp_path / "out.csv"
        one.to_csv(output, index=False)
        exported = pd.read_csv(output)
        assert len(exported) == 120
        assert exported.loc[0, "gbp_eur"] == pytest.approx(one.loc[0, "gbp_eur"])


def write_rows(path, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["variable", "observation_date", "release_date", "value",
                                                  "unit", "source", "transformation", "source_type"])
        writer.writeheader()
        writer.writerows(rows)


def row(observation, release, value):
    return {"variable": "uk_gdp_growth", "observation_date": observation, "release_date": release,
            "value": value, "unit": BY_CODE["uk_gdp_growth"].unit, "source": "synthetic fixture",
            "transformation": "identity", "source_type": "synthetic_fixture"}


def test_historical_ingestion_no_lookahead_and_provenance(engine, tmp_path):
    path = tmp_path / "input.csv"
    write_rows(path, [row("2020-12-01", "2021-02-15", 2), row("2021-03-01", "2021-05-15", 4)])
    with Session(engine) as session, pytest.raises(ValueError, match="missing"):
        import_history(session, path, "strict")
    with Session(engine) as session:
        import_history(session, path, "history", missing="omit")
    with Session(engine) as session:
        assert conditions_at(session, "history", date(2021, 3, 1))["values"]["uk_gdp_growth"] == 2
        assert conditions_at(session, "history", date(2021, 5, 1))["values"]["uk_gdp_growth"] == 2
        assert conditions_at(session, "history", date(2021, 6, 1))["values"]["uk_gdp_growth"] == 4
        record = session.scalar(select(EconomicObservation).where(EconomicObservation.month == date(2021, 6, 1)))
        assert record.observation_date == date(2021, 3, 1)
        assert record.release_date == date(2021, 5, 15)
        assert record.classification == "synthetic_fixture" and record.source == "synthetic fixture"
        json.dumps(diagnostics(session, "history"), allow_nan=False)
        with pytest.raises(ValueError):
            conditions_at(session, "history", date(2021, 1, 1))


def test_bad_historical_unit_rejected(engine, tmp_path):
    path = tmp_path / "input.csv"
    bad = row("2021-01-01", "2021-01-01", 2)
    bad["unit"] = "monthly"
    write_rows(path, [bad])
    with Session(engine) as session, pytest.raises(ValueError, match="unit"):
        import_history(session, path, "bad", missing="omit")


def test_economic_cli(engine, db_url, tmp_path, capsys):
    assert main(["validate-economics"]) == 0
    assert main(["list-scenarios"]) == 0
    assert main(["--database-url", db_url, "simulate-economics", "--scenario", "baseline", "--run", "cli", "--seed", "5"]) == 0
    output = tmp_path / "economics.csv"
    assert main(["--database-url", db_url, "export-economics", "--run", "cli", "--output", str(output)]) == 0
    assert main(["--database-url", db_url, "diagnose-economics", "--run", "cli"]) == 0
    assert main(["--database-url", db_url, "simulate-economics", "--scenario", "energy_crisis", "--run", "crisis", "--seed", "5"]) == 0
    assert main(["--database-url", db_url, "compare-economics", "--baseline", "cli", "--run", "crisis"]) == 0
    path = tmp_path / "history.csv"
    write_rows(path, [row("2020-12-01", "2021-02-15", 2)])
    assert main(["--database-url", db_url, "import-economics", str(path), "--run", "history", "--missing", "omit"]) == 0
    assert len(pd.read_csv(output)) == 120
    assert "baseline" in capsys.readouterr().out
