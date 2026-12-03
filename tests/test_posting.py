from datetime import date
from decimal import Decimal, localcontext

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from enterprisesim.models import Account, Company, FiscalPeriod, JournalEntry, JournalLine
from enterprisesim.money import to_minor_units
from enterprisesim.posting import PostingLine, post_journal
from enterprisesim.reports import trial_balance


def ids(engine):
    with Session(engine) as session:
        return session.scalar(select(Company.id)), session.scalar(select(FiscalPeriod.id).where(FiscalPeriod.year == 2021))


def post(engine, lines, reference="TEST-1", posting_date=date(2021, 6, 1), period_id=None):
    company, period = ids(engine)
    with Session(engine, expire_on_commit=False) as session:
        return post_journal(session, company_id=company, period_id=period_id or period,
                            reference=reference, posting_date=posting_date, description="Test", lines=lines)


def balanced(amount=Decimal("1.23")):
    return [PostingLine("1000", debit=amount), PostingLine("2000", credit=amount)]


def test_precision_exact_round_trip_and_trial_balance(seeded):
    amount = Decimal("12345678901234.56")
    post(seeded, balanced(amount))
    with Session(seeded) as session:
        entry = session.scalar(select(JournalEntry).where(JournalEntry.reference == "TEST-1"))
        assert entry.lines[0].debit == amount
        stored = session.execute(text("SELECT debit, typeof(debit) FROM journal_lines WHERE entry_id = :id AND debit > 0"),
                                 {"id": entry.id}).one()
        assert stored == (1234567890123456, "integer")
        rows = trial_balance(session, entry.company_id)
        assert sum(r.debit for r in rows) == sum(r.credit for r in rows)


@pytest.mark.parametrize("value", [Decimal("0.001"), Decimal("-1.001"), Decimal("NaN"),
                                   Decimal("Infinity"), Decimal("1.00000000000000000000000000001"),
                                   Decimal("92233720368547758.08")])
def test_invalid_money(value):
    with pytest.raises(ValueError):
        to_minor_units(value)


def test_maximum_money():
    assert to_minor_units(Decimal("92233720368547758.07")) == 9223372036854775807


def test_round_trip_with_low_decimal_context(seeded):
    amount = Decimal("12345678901234.56")
    post(seeded, balanced(amount))
    with localcontext() as context:
        context.prec = 6
        with Session(seeded) as session:
            line = session.scalar(select(JournalLine).where(JournalLine.debit == amount))
            assert line.debit == amount


@pytest.mark.parametrize("lines", [
    [PostingLine("1000", debit=Decimal("1")), PostingLine("2000", credit=Decimal("2"))],
    [PostingLine("1000", debit=Decimal("-1")), PostingLine("2000", credit=Decimal("-1"))],
    [PostingLine("1000", debit=Decimal("1"), credit=Decimal("1")), PostingLine("2000", credit=Decimal("1"))],
    [PostingLine("1000"), PostingLine("2000", credit=Decimal("1"))],
    [PostingLine("9999", debit=Decimal("1")), PostingLine("2000", credit=Decimal("1"))],
    [PostingLine("1000", debit=Decimal("1"))],
    [PostingLine("1000", debit=Decimal("0.001")), PostingLine("2000", credit=Decimal("0.001"))],
])
def test_invalid_journals_leave_no_records(seeded, lines):
    with pytest.raises(ValueError):
        post(seeded, lines)
    with Session(seeded) as session:
        assert session.scalar(select(JournalEntry).where(JournalEntry.reference == "TEST-1")) is None
        assert len(session.scalars(select(JournalLine)).all()) == 16


def test_invalid_period_and_closed_period(seeded):
    with pytest.raises(ValueError, match="fiscal period"):
        post(seeded, balanced(), posting_date=date(2022, 1, 1))
    with Session(seeded) as session, session.begin():
        period = session.scalar(select(FiscalPeriod).where(FiscalPeriod.year == 2021))
        period.is_open = False
    with pytest.raises(ValueError, match="fiscal period"):
        post(seeded, balanced())


def test_non_postable_account(seeded):
    with Session(seeded) as session, session.begin():
        account = session.scalar(select(Account).where(Account.code == "1000"))
        account.is_postable = False
    with pytest.raises(ValueError, match="postable"):
        post(seeded, balanced())


def test_duplicate_reference_protected(seeded):
    post(seeded, balanced())
    with pytest.raises(ValueError, match="already posted"):
        post(seeded, balanced())
    with Session(seeded) as session:
        assert len(session.scalars(select(JournalEntry)).all()) == 2
        assert len(session.scalars(select(JournalLine)).all()) == 18


def test_atomic_rollback_on_database_failure(seeded):
    with seeded.begin() as connection:
        connection.execute(text("CREATE TRIGGER reject_test_line BEFORE INSERT ON journal_lines "
                                "WHEN NEW.credit > 0 BEGIN SELECT RAISE(ABORT, 'test failure'); END"))
    with pytest.raises(IntegrityError):
        post(seeded, balanced())
    with Session(seeded) as session:
        assert session.scalar(select(JournalEntry).where(JournalEntry.reference == "TEST-1")) is None
        assert len(session.scalars(select(JournalLine)).all()) == 16


def test_database_constraints_reject_invalid_lines_and_duplicate_references(seeded):
    with Session(seeded) as session:
        entry = session.scalar(select(JournalEntry))
        account_id = entry.lines[0].account_id
        entry_id = entry.id
        period_id = entry.period_id
        company_id = entry.company_id
    with pytest.raises(IntegrityError):
        with seeded.begin() as connection:
            connection.execute(text("INSERT INTO journal_lines (entry_id, account_id, debit, credit) "
                                    "VALUES (:entry, :account, 1, 1)"), {"entry": entry_id, "account": account_id})
    with pytest.raises(IntegrityError):
        with seeded.begin() as connection:
            connection.execute(text("INSERT INTO journal_entries "
                                    "(company_id, period_id, reference, posting_date, description) "
                                    "VALUES (:company, :period, 'OPENING-2021', '2021-01-01', 'duplicate')"),
                               {"company": company_id, "period": period_id})


def test_other_company_period_rejected(seeded):
    company_id, period_id = ids(seeded)
    with Session(seeded) as session, session.begin():
        session.add(Company(name="Other company", headquarters="UK", industry="Manufacturing",
                            reporting_currency="GBP", annual_revenue_target=Decimal("1"),
                            employee_count=1, facility_count=1, gross_margin_target=Decimal("0.1"),
                            ebitda_margin_target=Decimal("0.1"), random_seed=1))
    with Session(seeded) as session:
        other_id = session.scalar(select(Company.id).where(Company.name == "Other company"))
    with Session(seeded) as session, pytest.raises(ValueError, match="fiscal period"):
        post_journal(session, company_id=other_id, period_id=period_id, reference="CROSS",
                     posting_date=date(2021, 1, 1), description="test", lines=balanced())
