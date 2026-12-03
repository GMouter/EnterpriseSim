import csv
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.db import initialize_database, make_engine
from enterprisesim.manufacturing.config import ManufacturingConfig, load_manufacturing_config
from enterprisesim.manufacturing.models import (
    BomLine, CustomerProfile, FactoryProfile, Material, ProductProfile, SupplierMaterial,
    SupplierProfile, WorkCentre, WorkforcePlan,
)
from enterprisesim.manufacturing.reports import bom_cost, centre_capacity, export_master_data, production_cost, validate_master_data
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.models import Company, JournalEntry, Product, ProductDivision
from enterprisesim.reports import opening_balance_sheet
from enterprisesim.seed import seed_database
from enterprisesim.cli import main


@pytest.mark.parametrize("change", [
    {"seed": -1},
    {"regional_weights": {"UK": float("nan"), "Europe": .35, "North America": .20}},
    {"regional_weights": {"UK": .50, "Europe": .35, "North America": .20}},
    {"maintenance_fraction": 1.0},
    {"factories": []},
])
def test_config_validation(change):
    data = load_manufacturing_config().model_dump()
    data.update(change)
    with pytest.raises(ValidationError):
        ManufacturingConfig.model_validate(data)


@pytest.fixture
def planning(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    return seeded


def test_seed_counts_and_idempotency(planning):
    with Session(planning) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    with Session(planning) as session:
        seed_database(session, load_config())
    with Session(planning) as session:
        summary = validate_master_data(session)
        assert {k: summary[k] for k in ("employees", "products", "materials", "customers", "suppliers")} == {
            "employees": 350, "products": 25, "materials": 60, "customers": 150, "suppliers": 80}
        assert summary["regional_weights"] == {"UK": "0.4500000000", "Europe": "0.3500000000",
                                               "North America": "0.2000000000"}
        assert len(session.scalars(select(ProductProfile).where(ProductProfile.product_type == "manufactured")).all()) == 22
        assert len(session.scalars(select(ProductProfile).where(ProductProfile.product_type == "service")).all()) == 2
        assert session.scalar(select(func.sum(WorkforcePlan.headcount))) == 350
        assert len(session.scalars(select(JournalEntry)).all()) == 1
        company = session.scalar(select(Company))
        rows = opening_balance_sheet(session, company.id)
        assert sum(r.debit for r in rows) == sum(r.credit for r in rows) == Decimal("52000000")


def test_seed_rejects_modified_records_atomically(planning):
    with Session(planning) as session, session.begin():
        session.scalar(select(Material).where(Material.code == "MAT-001")).description = "user changed"
    with Session(planning) as session, pytest.raises(ValueError, match="differs"):
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    with Session(planning) as session:
        assert session.scalar(select(Material).where(Material.code == "MAT-001")).description == "user changed"
        assert len(session.scalars(select(CustomerProfile)).all()) == 150


def test_capacity_bom_cost_and_export(planning, tmp_path):
    with Session(planning) as session:
        centre = session.scalar(select(WorkCentre))
        assert centre_capacity(centre) == Decimal("12960")
        costs = production_cost(session, "SKU-001")
        assert costs["material"] == bom_cost(session, "SKU-001")
        assert costs["total"] == sum(costs[key] for key in ("material", "machine", "labour"))
        output = tmp_path / "products.csv"
        assert export_master_data(session, output, "products") == 25
        with output.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 25 and rows[0]["sku"] == "SKU-001"


@pytest.mark.parametrize("kind", ["products", "materials", "customers", "suppliers", "supplier-materials",
                                  "workforce", "bom", "routings", "work-centres"])
def test_export_kinds(planning, tmp_path, kind):
    with Session(planning) as session:
        path = tmp_path / "export.csv"
        count = export_master_data(session, path, kind)
        with path.open(encoding="utf-8", newline="") as stream:
            assert len(list(csv.DictReader(stream))) == count


def test_validation_rejects_bad_bom_unit(planning):
    with Session(planning) as session, session.begin():
        session.scalar(select(BomLine)).unit = "invalid"
    with Session(planning) as session, pytest.raises(ValueError, match="units"):
        validate_master_data(session)


def test_supplier_coverage_and_alternatives(planning):
    with Session(planning) as session:
        counts = session.execute(select(SupplierMaterial.material_id, func.count()).group_by(SupplierMaterial.material_id)).all()
        assert len(counts) == 60
        assert any(count == 1 for _, count in counts)
        assert any(count > 1 for _, count in counts)
        supplier_ids = set(session.scalars(select(SupplierProfile.supplier_id)))
        assert set(session.scalars(select(SupplierMaterial.supplier_id))) == supplier_ids


def test_division_counts_and_cost_consistency(planning):
    with Session(planning) as session:
        counts = dict(session.execute(select(ProductDivision.name, func.count(Product.id))
                                      .join(Product, Product.division_id == ProductDivision.id)
                                      .group_by(ProductDivision.name)).all())
        assert counts == {"Industrial pumps": 6, "Hydraulic systems": 5, "Precision components": 6,
                          "Industrial control systems": 4, "Spare parts and servicing": 4}
        assert sum(session.scalars(select(ProductDivision.annual_revenue_target))) == Decimal("80000000")
        for profile in session.scalars(select(ProductProfile).where(ProductProfile.product_type == "manufactured")):
            assert profile.standard_cost == production_cost(session, profile.sku)["total"]


def test_reproducibility_between_databases(planning, tmp_path):
    url = f"sqlite:///{(tmp_path / 'other.db').as_posix()}"
    initialize_database(url)
    other = make_engine(url)
    try:
        with Session(other) as session:
            seed_database(session, load_config())
        with Session(other) as session:
            seed_manufacturing(session, load_config(), load_manufacturing_config())
        with Session(planning) as first, Session(other) as second:
            query = select(CustomerProfile.code, CustomerProfile.demand_weight).order_by(CustomerProfile.code)
            assert first.execute(query).all() == second.execute(query).all()
    finally:
        other.dispose()


def test_manufacturing_cli(planning, db_url, tmp_path, capsys):
    for command in ("validate-master-data", "product-catalogue", "work-centre-capacity",
                    "workforce-report", "customer-concentration", "supplier-dependencies"):
        assert main(["--database-url", db_url, command]) == 0
    assert main(["--database-url", db_url, "bom-cost", "--sku", "SKU-001"]) == 0
    target = tmp_path / "bom.csv"
    assert main(["--database-url", db_url, "export-master-data", "--kind", "bom", "--output", str(target)]) == 0
    assert target.exists()
    assert "210 employees" in capsys.readouterr().out
