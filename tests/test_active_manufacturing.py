from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.cli import main
from enterprisesim.manufacturing.active import activate, load_policy, resolve
from enterprisesim.manufacturing.activation_models import ManufacturingRevision
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.manufacturing.design_comparison import compare_designs
from enterprisesim.manufacturing.design_config import DesignConfig, load_design_config
from enterprisesim.manufacturing.models import ProductProfile, RoutingOperation, WorkCentre
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.manufacturing.standard_cost import StandardCostCalculator
from enterprisesim.models import Company, JournalEntry
from enterprisesim.reports import opening_balance_sheet


@pytest.fixture
def planning(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    return seeded


def test_activation_versioning_conflict_and_original_preserved(planning):
    name = load_config().name
    with Session(planning) as session:
        before = [(x.id, x.machine_count) for x in session.scalars(select(WorkCentre).order_by(WorkCentre.id))]
        routes = len(session.scalars(select(RoutingOperation)).all())
    with Session(planning) as session:
        first = activate(session, name)
        assert first["design"] == "hybrid"
        assert activate(session, name) == first
        with pytest.raises(ValueError, match="explicit replace"):
            activate(session, name, design="original")
        original = activate(session, name, design="original", replace=True)
        assert original["design"] == "original"
    with Session(planning) as session:
        original_cost = StandardCostCalculator(session, name).calculate("SKU-001")
        assert all(op["source"] == "internal" for op in original_cost["operations"])
        assert original_cost["components_gbp"]["outsourced_processing"] == 0
    with Session(planning) as session:
        activate(session, name, replace=True)
    with Session(planning) as session:
        assert len(session.scalars(select(ManufacturingRevision)).all()) == 2
        assert [(x.id, x.machine_count) for x in session.scalars(select(WorkCentre).order_by(WorkCentre.id))] == before
        assert len(session.scalars(select(RoutingOperation)).all()) == routes
    with Session(planning) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())


def test_same_version_rejects_changed_content_and_master_drift(planning):
    name = load_config().name
    with Session(planning) as session:
        activate(session, name)
    with Session(planning) as session:
        data = load_policy().model_dump()
        data["variable_machine_gbp_per_hour"] = Decimal("9")
        with pytest.raises(ValueError, match="version already exists"):
            activate(session, name, policy=load_policy().model_validate(data))
    with Session(planning) as session:
        centre = session.scalar(select(WorkCentre).where(WorkCentre.code == "A-WC1"))
        centre.machine_count += 1
        session.commit()
        with pytest.raises(ValueError, match="master data changed"):
            resolve(session, name)


def test_config_validation_and_legacy_snapshot():
    data = load_design_config().model_dump()
    data["designs"]["hybrid"]["outsourced_centres"] = []
    with pytest.raises(ValidationError):
        DesignConfig.model_validate(data)
    data["version"] = "2026-11-25.1"
    del data["designs"]["hybrid"]["outsourced_centres"]
    assert DesignConfig.model_validate(data).designs["hybrid"].outsourced_centres == ["WC1"]
    with pytest.raises(ValidationError):
        load_policy().model_validate({**load_policy().model_dump(), "normal_capacity_fraction": 0})


def test_cli_activation_and_reports(planning, db_url, capsys):
    base = ["--database-url", db_url]
    assert main(base + ["active-manufacturing"]) == 1
    assert main(base + ["activate-manufacturing"]) == 0
    assert main(base + ["active-manufacturing"]) == 0
    assert "hybrid" in capsys.readouterr().out
    assert main(base + ["standard-cost", "--sku", "SKU-001"]) == 0
    assert "outsourced_processing" in capsys.readouterr().out
    assert main(base + ["active-manufacturing-report"]) == 0
    assert "direct_idle" in capsys.readouterr().out
    assert main(base + ["activate-manufacturing", "--design", "original"]) == 1


def test_revision_immutable_and_failed_activation_atomic(planning):
    name = load_config().name
    with Session(planning) as session:
        activate(session, name)
    with Session(planning) as session:
        revision = session.scalar(select(ManufacturingRevision))
        revision.payload = "{}"
        with pytest.raises(ValueError, match="immutable"):
            session.commit()
        session.rollback()
    with Session(planning) as session:
        with pytest.raises(ValueError, match="explicit replace"):
            activate(session, name, design="original")
    with Session(planning) as session:
        assert len(session.scalars(select(ManufacturingRevision)).all()) == 1
        assert resolve(session, name)[1].design_name == "hybrid"


def test_hybrid_feasibility_cost_and_payroll_reconciliation(planning):
    name = load_config().name
    with Session(planning) as session:
        activate(session, name)
    with Session(planning) as session:
        calculator = StandardCostCalculator(session, name)
        report = calculator.annual_report()
        hybrid = report["feasibility"]
        previous = compare_designs(session, name, load_design_config())["designs"]["hybrid"]
        assert hybrid == previous
        assert hybrid["fixed_mix_feasible_revenue"] == pytest.approx(70802163.79, abs=1)
        assert hybrid["optimized_revenue"] == pytest.approx(76238156.87, abs=1)
        assert hybrid["work_centres"]["A-WC1"]["optimized_hours"] == 0
        cost = calculator.calculate("SKU-001")
        costs = cost["components_gbp"]
        external = [x for x in cost["operations"] if x["source"] == "outsourced"]
        assert len(external) == 1
        assert external[0]["machine_hours_per_good_unit"] == 0
        assert costs["outsourced_processing"] == external[0]["outsourced_units_per_good_unit"] * Decimal("95")
        assert cost["inventory_standard_cost_gbp"] == sum(costs.values())
        assert not cost["selling_admin_included"]
        assert report["manufactured_cost_components_gbp"]["outsourced_processing"] == pytest.approx(Decimal(str(hybrid["outsourcing_cost_gbp"])), abs=Decimal(".01"))
        payroll = report["payroll_gbp"]
        assert payroll["total"] == Decimal("14403600")
        assert payroll["direct_absorbed"] + payroll["direct_idle"] == payroll["direct_total"]
        assert payroll["direct_total"] + payroll["indirect_manufacturing"] + payroll["selling_admin"] == payroll["total"]
        assert report["fixed_overhead_absorbed_gbp"] + report["fixed_overhead_unabsorbed_gbp"] == report["fixed_overhead_pool_gbp"]
        assert report["depreciation_absorbed_gbp"] + report["depreciation_unabsorbed_gbp"] == report["depreciation_pool_gbp"]
        assert report["gross_margin"] is None and report["ebitda"] is None
        with pytest.raises(ValueError, match="unavailable"):
            calculator.calculate("SKU-024")
        company = session.scalar(select(Company).where(Company.name == name))
        bs = opening_balance_sheet(session, company.id)
        totals = {kind: sum((r.debit - r.credit for r in bs if r.classification == kind), Decimal(0))
                  for kind in ("asset", "liability", "equity")}
        assert totals == {"asset": Decimal("52000000"), "liability": Decimal("-32000000"),
                          "equity": Decimal("-20000000")}
        assert len(session.scalars(select(JournalEntry)).all()) == 1
