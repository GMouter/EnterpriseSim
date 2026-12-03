"""Idempotent master data and opening ledger creation."""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.chart import CHART
from enterprisesim.config import CompanyConfig
from enterprisesim.models import Account, Company, Currency, Department, Facility, FiscalPeriod, JournalEntry, ProductDivision
from enterprisesim.posting import PostingLine, post_journal_in_transaction

OPENING_REFERENCE = "OPENING-2021"


def _ensure(session: Session, model, keys: dict, values: dict):
    obj = session.scalar(select(model).filter_by(**keys))
    if obj is None:
        obj = model(**keys, **values)
        session.add(obj)
        session.flush()
    else:
        for field, value in values.items():
            if getattr(obj, field) != value:
                raise ValueError(f"Existing {model.__name__} {keys} differs in {field}")
    return obj


def seed_database(session: Session, config: CompanyConfig) -> None:
    chart = {code: (name, classification, normal) for code, name, classification, normal in CHART}
    unknown = set(config.opening_balances) - set(chart)
    if unknown:
        raise ValueError(f"Unknown opening accounts: {', '.join(sorted(unknown))}")
    if any(chart[code][1] not in {"asset", "liability", "equity"} for code in config.opening_balances):
        raise ValueError("opening balances must use balance sheet accounts")
    if any(chart[code][1] == "asset" and chart[code][2] != "debit" for code in config.opening_balances):
        raise ValueError("opening balance configuration does not support contra accounts")
    if config.historical_start != 2021:
        raise ValueError("the specified opening journal requires historical start year 2021")
    debit = sum((amount for code, amount in config.opening_balances.items() if chart[code][2] == "debit"), Decimal(0))
    credit = sum((amount for code, amount in config.opening_balances.items() if chart[code][2] == "credit"), Decimal(0))
    if debit != credit:
        raise ValueError("opening assets must equal liabilities plus equity")
    with session.begin():
        currency_names = {"GBP": "Pound sterling", "EUR": "Euro", "USD": "US dollar"}
        for code in config.transaction_currencies:
            _ensure(session, Currency, {"code": code}, {"name": currency_names.get(code, code)})
        company = _ensure(session, Company, {"name": config.name}, {
            "headquarters": config.headquarters, "industry": config.industry,
            "reporting_currency": config.reporting_currency,
            "annual_revenue_target": config.annual_revenue_target,
            "employee_count": config.employee_count, "facility_count": config.facility_count,
            "gross_margin_target": config.gross_margin_target,
            "ebitda_margin_target": config.ebitda_margin_target, "random_seed": config.random_seed,
        })
        for number in range(1, config.facility_count + 1):
            _ensure(session, Facility, {"company_id": company.id, "name": f"Manufacturing facility {number}"},
                    {"location": config.headquarters})
        for name in ("Manufacturing", "Engineering", "Supply chain", "Sales and service", "Finance and administration"):
            _ensure(session, Department, {"company_id": company.id, "name": name}, {})
        for division in config.divisions:
            _ensure(session, ProductDivision, {"company_id": company.id, "name": division.name},
                    {"annual_revenue_target": division.annual_revenue_target})
        periods = {}
        years = list(range(config.historical_start, config.historical_end + 1)) + list(range(config.forecast_start, config.forecast_end + 1))
        for year in years:
            periods[year] = _ensure(session, FiscalPeriod, {"company_id": company.id, "year": year},
                                    {"start_date": date(year, 1, 1), "end_date": date(year, 12, 31)})
        for code, name, classification, normal in CHART:
            _ensure(session, Account, {"company_id": company.id, "code": code},
                    {"name": name, "classification": classification, "normal_balance": normal, "is_postable": True})
        lines = [
            PostingLine(code, debit=amount if chart[code][2] == "debit" else Decimal(0),
                        credit=amount if chart[code][2] == "credit" else Decimal(0))
            for code, amount in config.opening_balances.items() if amount != 0
        ]
        existing = session.scalar(select(JournalEntry).where(
            JournalEntry.company_id == company.id, JournalEntry.reference == OPENING_REFERENCE))
        if existing is None:
            post_journal_in_transaction(session, company_id=company.id, period_id=periods[2021].id,
                                        reference=OPENING_REFERENCE, posting_date=date(2021, 1, 1),
                                        description="Opening balance sheet", lines=lines)
        else:
            expected = sorted((line.account_code, line.debit, line.credit) for line in lines)
            actual = sorted((session.get(Account, line.account_id).code, line.debit, line.credit) for line in existing.lines)
            if (existing.posting_date != date(2021, 1, 1) or existing.period_id != periods[2021].id
                    or existing.description != "Opening balance sheet" or actual != expected):
                raise ValueError("existing opening journal does not match configuration")
