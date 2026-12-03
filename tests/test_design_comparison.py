from decimal import Decimal

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.health import load_health_config, preview_health
from enterprisesim.commercial.receivables import seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.design_comparison import compare_designs, operation_inputs
from enterprisesim.manufacturing.design_config import DesignConfig, Operation, load_design_config
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import JournalEntry


@pytest.fixture
def planning(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    return seeded


def test_cascading_yield_and_setup():
    operations = [Operation(centre="WC1", machine_hours=2, labour_hours=.5, setup_hours=1, yield_fraction=.98),
                  Operation(centre="WC2", machine_hours=1, labour_hours=1, setup_hours=2, yield_fraction=.9)]
    hours = operation_inputs(operations, 10)
    assert hours[0][0] == pytest.approx(2.1 / (.98 * .9))
    assert hours[0][1] == pytest.approx(.6 / (.98 * .9))
    assert hours[1][0] == pytest.approx(1.2 / .9)


def test_configuration_rejects_bad_values():
    data = load_design_config().model_dump()
    data["designs"]["revised"]["centres"]["A-WC1"] = 0
    with pytest.raises(ValidationError):
        DesignConfig.model_validate(data)


def test_optimization_respects_capacities_and_make_buy(planning):
    with Session(planning) as session:
        result = compare_designs(session, load_config().name, load_design_config())
        original, revised, hybrid = (result["designs"][name] for name in ("original", "revised", "hybrid"))
        for design in (original, revised, hybrid):
            assert 0 < design["fixed_mix_feasible_revenue"] <= design["optimized_revenue"] <= 80000000.01
            for centre in design["work_centres"].values():
                assert centre["optimized_hours"] <= centre["capacity_hours"] + .01
            for site in design["labour"].values():
                assert site["optimized_hours"] <= site["capacity_hours"] + .01
            assert design["gross_margin"] is None and design["ebitda"] is None
            assert sum(design["annual_workforce_cost_gbp"].values()) == pytest.approx(14403600)
        assert hybrid["outsourcing_cost_gbp"] > 0
        assert hybrid["work_centres"]["A-WC1"]["optimized_hours"] == 0
        assert original["work_centres"]["B-WC1"]["reference_hours"] > original["work_centres"]["B-WC3"]["reference_hours"]
        assert len(session.scalars(select(JournalEntry)).all()) == 1


def test_health_preview_reconciles_without_modification(planning):
    with Session(planning) as session:
        seed_opening_receivables(session, load_config().name)
    with Session(planning) as session:
        result = preview_health(session, load_config().name, load_health_config())
        assert result["reference"]["reconciled"]
        for profile in result["profiles"].values():
            assert Decimal(profile["allocated_gbp"]) == Decimal("12000000")
            assert sum(Decimal(profile[k]) for k in ("current_gbp", "overdue_1_30_gbp", "overdue_31_plus_gbp")) == Decimal("12000000")
        assert len(session.scalars(select(JournalEntry)).all()) == 1
