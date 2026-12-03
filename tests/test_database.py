from datetime import date
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from enterprisesim.config import load_config
from enterprisesim.db import initialize_database
from enterprisesim.models import Account, Company, Currency, Department, Facility, FiscalPeriod, JournalEntry, JournalLine, ProductDivision
from enterprisesim.reports import opening_balance_sheet, trial_balance
from enterprisesim.seed import seed_database


def test_in_memory_initialisation_is_rejected():
    with pytest.raises(ValueError, match="persistent SQLite"):
        initialize_database("sqlite:///:memory:")


def test_migration_upgrade_idempotent_and_downgrade(db_url, engine):
    initialize_database(db_url)
    names = set(inspect(engine).get_table_names())
    assert {"companies", "facilities", "departments", "product_divisions", "products", "customers",
            "suppliers", "currencies", "exchange_rates", "fiscal_periods", "accounts",
            "journal_entries", "journal_lines", "alembic_version"} <= names
    config = Config("alembic.ini")
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "base")
    assert "companies" not in inspect(engine).get_table_names()
    initialize_database(db_url)
    assert "companies" in inspect(engine).get_table_names()


def test_seed_idempotency_and_master_data(seeded):
    with Session(seeded) as session:
        seed_database(session, load_config())
    with Session(seeded) as session:
        assert len(session.scalars(select(Company)).all()) == 1
        assert len(session.scalars(select(Facility)).all()) == 2
        assert len(session.scalars(select(Department)).all()) == 5
        assert len(session.scalars(select(ProductDivision)).all()) == 5
        assert set(session.scalars(select(Currency.code))) == {"GBP", "EUR", "USD"}
        assert len(session.scalars(select(FiscalPeriod)).all()) == 10
        assert len(session.scalars(select(Account)).all()) >= 25
        assert len(session.scalars(select(JournalEntry)).all()) == 1
        assert len(session.scalars(select(JournalLine)).all()) == 16


def test_changed_existing_company_is_rejected(seeded):
    config = load_config().model_copy(update={"employee_count": 351})
    with Session(seeded) as session, pytest.raises(ValueError, match="differs"):
        seed_database(session, config)
    with Session(seeded) as session:
        assert session.scalar(select(Company.employee_count)) == 350


def test_opening_reconciliation(seeded):
    with Session(seeded) as session:
        company = session.scalar(select(Company))
        rows = opening_balance_sheet(session, company.id)
        totals = {kind: sum((r.debit - r.credit for r in rows if r.classification == kind), Decimal(0))
                  for kind in ("asset", "liability", "equity")}
        assert totals == {"asset": Decimal("52000000"), "liability": Decimal("-32000000"),
                          "equity": Decimal("-20000000")}
        trial = trial_balance(session, company.id, as_of=date(2021, 1, 1))
        assert sum(r.debit for r in trial) == sum(r.credit for r in trial) == Decimal("52000000")
        assert trial_balance(session, company.id, as_of=date(2020, 12, 31)) == []


def test_sqlite_foreign_keys_enabled(engine):
    with engine.connect() as connection:
        assert connection.scalar(text("PRAGMA foreign_keys")) == 1
