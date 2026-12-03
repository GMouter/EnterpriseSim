from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.models import OpeningReceivable
from enterprisesim.commercial.receivables import reconcile_opening, seed_opening_receivables
from enterprisesim.config import load_config
from enterprisesim.manufacturing.feasibility import feasibility_audit
from enterprisesim.manufacturing.seed import seed_manufacturing
from enterprisesim.manufacturing.config import load_manufacturing_config
from enterprisesim.models import JournalEntry


@pytest.fixture
def planning(seeded):
    with Session(seeded) as session:
        seed_manufacturing(session, load_config(), load_manufacturing_config())
    return seeded


def test_reference_audit(planning):
    with Session(planning) as session:
        report = feasibility_audit(session, load_config().name)
        assert report["target_revenue_gbp"] == "80000000.00"
        assert len(report["products"]) == 25
        assert len(report["work_centres"]) == 6
        assert all(centre["practical_utilisation"] > 5 for centre in report["work_centres"])
        assert report["factories"][1]["direct_labour_utilisation"] > 2
        assert len(report["material_requirements"]) > 0


def test_opening_receivables_reconcile_and_are_idempotent(planning):
    for _ in range(2):
        with Session(planning) as session:
            seed_opening_receivables(session, load_config().name)
    with Session(planning) as session:
        result = reconcile_opening(session, load_config().name)
        assert result["count"] == 150
        assert result["reconciled"]
        assert Decimal(result["subledger_gbp"]) == Decimal("12000000")
        rows = session.scalars(select(OpeningReceivable)).all()
        assert all(row.currency_code == "GBP" and row.original_amount == row.carrying_gbp for row in rows)
        assert any(row.due_date < __import__("datetime").date(2021, 1, 1) for row in rows)
        assert any(row.due_date >= __import__("datetime").date(2021, 1, 1) for row in rows)
        assert len(session.scalars(select(JournalEntry)).all()) == 1


def test_opening_seed_detects_modification(planning):
    with Session(planning) as session:
        seed_opening_receivables(session, load_config().name)
    with Session(planning) as session, session.begin():
        session.scalar(select(OpeningReceivable)).carrying_gbp += Decimal("0.01")
    with Session(planning) as session, pytest.raises(ValueError, match="differs"):
        seed_opening_receivables(session, load_config().name)
    with Session(planning) as session:
        assert not reconcile_opening(session, load_config().name)["reconciled"]
