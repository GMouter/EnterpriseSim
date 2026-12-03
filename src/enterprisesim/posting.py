"""Atomic, reporting-currency double-entry posting."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.models import Account, FiscalPeriod, JournalEntry, JournalLine
from enterprisesim.money import to_minor_units


@dataclass(frozen=True)
class PostingLine:
    account_code: str
    debit: Decimal = Decimal("0")
    credit: Decimal = Decimal("0")


def post_journal(
    session: Session, *, company_id: int, period_id: int, reference: str,
    posting_date: date, description: str, lines: list[PostingLine],
) -> JournalEntry:
    """Own a transaction; callers must pass a session without an active transaction."""
    with session.begin():
        entry = post_journal_in_transaction(
            session, company_id=company_id, period_id=period_id, reference=reference,
            posting_date=posting_date, description=description, lines=lines,
        )
    return entry


def post_journal_in_transaction(
    session: Session, *, company_id: int, period_id: int, reference: str,
    posting_date: date, description: str, lines: list[PostingLine],
) -> JournalEntry:
    """Post within an existing transaction; the caller must roll back on failure."""
    if not session.in_transaction():
        raise ValueError("an active transaction is required")
    if not reference.strip() or len(reference) > 100 or not description.strip() or len(description) > 500:
        raise ValueError("a valid reference and description are required")
    if len(lines) < 2:
        raise ValueError("a journal needs at least two lines")
    period = session.get(FiscalPeriod, period_id)
    if (period is None or period.company_id != company_id or not period.is_open
            or not period.start_date <= posting_date <= period.end_date):
        raise ValueError("posting date must be in an open fiscal period for the company")
    if session.scalar(select(JournalEntry.id).where(
        JournalEntry.company_id == company_id, JournalEntry.reference == reference
    )) is not None:
        raise ValueError("journal reference already posted")
    codes = {line.account_code for line in lines}
    accounts = {
        account.code: account for account in session.scalars(
            select(Account).where(Account.company_id == company_id, Account.code.in_(codes))
        )
    }
    if len(accounts) != len(codes) or any(not account.is_postable for account in accounts.values()):
        raise ValueError("all accounts must exist, belong to the company and be postable")
    debit_total = credit_total = 0
    for line in lines:
        debit, credit = to_minor_units(line.debit), to_minor_units(line.credit)
        if not ((debit > 0 and credit == 0) or (credit > 0 and debit == 0)):
            raise ValueError("each line must contain exactly one positive debit or credit")
        debit_total += debit
        credit_total += credit
    if debit_total != credit_total:
        raise ValueError("journal debits and credits must balance exactly")
    entry = JournalEntry(
        company_id=company_id, period_id=period_id, reference=reference,
        posting_date=posting_date, description=description,
        lines=[JournalLine(account_id=accounts[line.account_code].id, debit=line.debit, credit=line.credit)
               for line in lines],
    )
    session.add(entry)
    session.flush()
    return entry
