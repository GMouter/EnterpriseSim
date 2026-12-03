"""Read-only reports computed from journal lines."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.models import Account, JournalEntry, JournalLine
from enterprisesim.money import from_minor_units, to_minor_units
from enterprisesim.seed import OPENING_REFERENCE


@dataclass(frozen=True)
class Balance:
    code: str
    name: str
    classification: str
    debit: Decimal
    credit: Decimal


def trial_balance(session: Session, company_id: int, as_of: date | None = None,
                  reference: str | None = None) -> list[Balance]:
    query = (select(Account, JournalLine.debit, JournalLine.credit)
             .join(JournalLine, JournalLine.account_id == Account.id)
             .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
             .where(Account.company_id == company_id, JournalEntry.company_id == company_id))
    if as_of is not None:
        query = query.where(JournalEntry.posting_date <= as_of)
    if reference is not None:
        query = query.where(JournalEntry.reference == reference)
    totals: dict[str, tuple[Account, int]] = {}
    for account, debit, credit in session.execute(query):
        previous = totals.get(account.code, (account, 0))[1]
        totals[account.code] = (account, previous + to_minor_units(debit) - to_minor_units(credit))
    result = []
    for code, (account, net) in sorted(totals.items()):
        if net:
            result.append(Balance(code, account.name, account.classification,
                                  from_minor_units(max(net, 0)), from_minor_units(max(-net, 0))))
    return result


def opening_balance_sheet(session: Session, company_id: int) -> list[Balance]:
    return trial_balance(session, company_id, reference=OPENING_REFERENCE)
