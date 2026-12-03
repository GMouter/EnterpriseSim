"""Local CSV input, with point-in-time selection and explicit missing policy."""

import csv
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.economics.definitions import BY_CODE
from enterprisesim.economics.models import EconomicObservation, EconomicRun
from enterprisesim.economics.simulation import months
from enterprisesim.economics.store import register_variables


@dataclass(frozen=True)
class InputRow:
    variable: str
    observation_date: date
    release_date: date
    value: float
    unit: str
    source: str
    transformation: str
    source_type: str


def read_csv(path: str | Path) -> list[InputRow]:
    required = {"variable", "observation_date", "release_date", "value", "unit", "source", "transformation", "source_type"}
    result = []
    seen = set()
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or set(reader.fieldnames) != required:
            raise ValueError(f"CSV headers must be exactly: {', '.join(sorted(required))}")
        for number, row in enumerate(reader, 2):
            try:
                variable = row["variable"]
                observation = date.fromisoformat(row["observation_date"])
                release = date.fromisoformat(row["release_date"])
                value = float(row["value"])
                if variable not in BY_CODE:
                    raise ValueError("unknown variable")
                definition = BY_CODE[variable]
                if (release < observation or not math.isfinite(value) or not definition.minimum <= value <= definition.maximum
                        or row["unit"] != definition.unit or not row["source"].strip() or len(row["source"]) > 200
                        or not row["transformation"].strip() or len(row["transformation"]) > 200
                        or row["source_type"] not in {"historical_observation", "synthetic_fixture"}):
                    raise ValueError("invalid date, value, unit, source, transformation, or source_type")
                key = (variable, observation, release)
                if key in seen:
                    raise ValueError("duplicate observation/release")
                seen.add(key)
                result.append(InputRow(variable, observation, release, value, row["unit"], row["source"],
                                       row["transformation"], row["source_type"]))
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"invalid historical CSV row {number}: {exc}") from exc
    if not result:
        raise ValueError("historical CSV contains no observations")
    return result


def import_history(session: Session, path: str | Path, run_name: str,
                   missing: Literal["error", "omit"] = "error",
                   selection: Literal["latest_available", "exact_month"] = "latest_available") -> int:
    if missing not in {"error", "omit"} or selection not in {"latest_available", "exact_month"}:
        raise ValueError("invalid missing or selection policy")
    if not run_name.strip() or len(run_name) > 100:
        raise ValueError("invalid run name")
    raw = read_csv(path)
    selected: list[tuple[date, InputRow]] = []
    for when in months():
        for variable in sorted({row.variable for row in raw}):
            candidates = [row for row in raw if row.variable == variable and row.observation_date <= when
                          and row.release_date <= when
                          and (selection == "latest_available" or (row.observation_date.year, row.observation_date.month) == (when.year, when.month))]
            if not candidates:
                if missing == "error":
                    raise ValueError(f"missing available observation for {variable} at {when}")
                continue
            selected.append((when, max(candidates, key=lambda row: (row.observation_date, row.release_date))))
    if not selected:
        raise ValueError("no observations are available within the model horizon")
    with session.begin():
        register_variables(session)
        if session.scalar(select(EconomicRun.id).where(EconomicRun.name == run_name)) is not None:
            raise ValueError("run name already exists")
        run = EconomicRun(name=run_name, mode="historical", seed=None, scenario_id=None,
                          config_json=f'{{"missing":"{missing}","selection":"{selection}"}}')
        session.add(run)
        session.flush()
        run_id = run.id
        for when, row in selected:
            session.add(EconomicObservation(run_id=run_id, month=when, variable_code=row.variable,
                        value=row.value, classification=row.source_type, source=row.source,
                        observation_date=row.observation_date, release_date=row.release_date,
                        source_unit=row.unit, transformation=row.transformation))
    return run_id
