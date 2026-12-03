"""Persistence, exports and date-specific economic query interface."""

import json
from datetime import date

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.economics.config import ModelConfig
from enterprisesim.economics.definitions import CODES, DEFINITIONS
from enterprisesim.economics.models import EconomicObservation, EconomicRegime, EconomicRun, EconomicScenario, EconomicShock, EconomicVariable
from enterprisesim.economics.simulation import simulate


def register_variables(session: Session) -> None:
    for item in DEFINITIONS:
        existing = session.get(EconomicVariable, item.code)
        values = (item.label, item.unit, item.kind, "monthly", item.minimum, item.maximum)
        if existing is None:
            session.add(EconomicVariable(code=item.code, label=item.label, unit=item.unit, kind=item.kind,
                                         frequency="monthly", minimum=item.minimum, maximum=item.maximum))
        elif (existing.label, existing.unit, existing.kind, existing.frequency, existing.minimum, existing.maximum) != values:
            raise ValueError(f"persisted variable definition differs: {item.code}")
    session.flush()


def save_simulation(session: Session, config: ModelConfig, scenario_name: str, run_name: str, seed: int) -> int:
    if not run_name.strip() or len(run_name) > 100:
        raise ValueError("run name must be nonempty and at most 100 characters")
    if scenario_name not in config.scenarios:
        raise ValueError(f"unknown scenario: {scenario_name}")
    scenario = config.scenarios[scenario_name]
    path = simulate(config, scenario, seed)
    with session.begin():
        register_variables(session)
        if session.scalar(select(EconomicRun.id).where(EconomicRun.name == run_name)) is not None:
            raise ValueError("run name already exists")
        db_scenario = EconomicScenario(name=scenario_name, definition_json=scenario.model_dump_json())
        session.add(db_scenario)
        session.flush()
        for shock in scenario.shocks:
            session.add(EconomicShock(scenario_id=db_scenario.id, variable_code=shock.variable,
                                      start_date=shock.start, magnitude=shock.magnitude, duration=shock.duration,
                                      persistence=shock.persistence, recovery=shock.recovery))
        run = EconomicRun(name=run_name, mode="synthetic", seed=seed, scenario_id=db_scenario.id,
                          config_json=config.model_dump_json())
        session.add(run)
        session.flush()
        run_id = run.id
        for month in path:
            session.add(EconomicRegime(run_id=run_id, month=month.date, regime=month.regime))
            for code, value in month.values.items():
                session.add(EconomicObservation(
                    run_id=run_id, month=month.date, variable_code=code, value=value,
                    classification="synthetic_history" if month.date.year <= 2025 else "forecast_scenario",
                    source="synthetic model", observation_date=month.date, release_date=None,
                    source_unit=next(item.unit for item in DEFINITIONS if item.code == code),
                    transformation="model output",
                ))
    return run_id


def get_run(session: Session, name: str) -> EconomicRun:
    run = session.scalar(select(EconomicRun).where(EconomicRun.name == name))
    if run is None:
        raise ValueError(f"economic run not found: {name}")
    return run


def conditions_at(session: Session, run_name: str, when: date) -> dict[str, object]:
    if when.day != 1:
        raise ValueError("conditions are available at the first day of each month")
    run = get_run(session, run_name)
    rows = session.scalars(select(EconomicObservation).where(
        EconomicObservation.run_id == run.id, EconomicObservation.month == when)).all()
    if not rows:
        raise ValueError(f"no economic observations for {run_name} at {when}")
    regime = session.scalar(select(EconomicRegime.regime).where(EconomicRegime.run_id == run.id, EconomicRegime.month == when))
    return {"date": when, "run": run_name, "regime": regime,
            "values": {row.variable_code: row.value for row in rows}}


def dataset(session: Session, run_name: str) -> pd.DataFrame:
    run = get_run(session, run_name)
    rows = session.execute(select(EconomicObservation.month, EconomicObservation.variable_code, EconomicObservation.value)
                           .where(EconomicObservation.run_id == run.id)).all()
    if not rows:
        raise ValueError("economic run has no observations")
    frame = pd.DataFrame(rows, columns=["date", "variable", "value"]).pivot(index="date", columns="variable", values="value")
    frame.columns.name = None
    regimes = session.execute(select(EconomicRegime.month, EconomicRegime.regime).where(EconomicRegime.run_id == run.id)).all()
    if regimes:
        frame["regime"] = pd.Series(dict(regimes))
    else:
        frame["regime"] = None
    return frame.reset_index().sort_values("date").reset_index(drop=True)


def diagnostics(session: Session, run_name: str) -> dict[str, object]:
    run = get_run(session, run_name)
    frame = dataset(session, run_name)
    stats = {}
    for column in frame.select_dtypes(include="number").columns:
        series = frame[column]
        autocorrelation = float(series.autocorr()) if series.count() > 2 and series.std() > 0 else None
        if autocorrelation is not None and pd.isna(autocorrelation):
            autocorrelation = None
        stats[column] = {
            "mean": float(series.mean()), "std": float(series.std()) if series.count() > 1 else None,
            "min": float(series.min()), "max": float(series.max()),
            "autocorrelation_lag1": autocorrelation,
            "missing_in_available_months": int(series.isna().sum()),
        }
    reproducible = None
    if run.mode == "synthetic" and run.seed is not None and run.scenario_id is not None:
        config = ModelConfig.model_validate_json(run.config_json)
        scenario = session.get(EconomicScenario, run.scenario_id)
        if scenario is None or scenario.name not in config.scenarios:
            raise ValueError("stored scenario is inconsistent with run configuration")
        if config.scenarios[scenario.name].model_dump(mode="json") != json.loads(scenario.definition_json):
            raise ValueError("stored scenario differs from run configuration")
        if any(code not in frame for code in CODES):
            raise ValueError("synthetic run is missing economic series")
        generated = simulate(config, config.scenarios[scenario.name], run.seed)
        observed = {row.date: row for row in generated}
        reproducible = all(
            row["date"] in observed and row["regime"] == observed[row["date"]].regime
            and all(row[code] == observed[row["date"]].values[code] for code in CODES)
            for _, row in frame.iterrows()
        ) and len(frame) == len(generated)
    numeric = frame.select_dtypes(include="number")
    levels = numeric.corr().astype(object)
    changes = numeric.diff().corr().astype(object)
    return {"run": run_name, "mode": run.mode, "seed": run.seed, "months": len(frame),
            "expected_months": 120, "missing_months": 120 - len(frame),
            "missing_observations": {code: 120 - int(frame[code].count()) if code in frame else 120 for code in CODES},
            "reproducible": reproducible,
            "regime_frequencies": frame["regime"].value_counts(normalize=True).to_dict(),
            "variables": stats,
            "level_correlations": levels.where(pd.notna(levels), None).to_dict(),
            "change_correlations": changes.where(pd.notna(changes), None).to_dict()}
