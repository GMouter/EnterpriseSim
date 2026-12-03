"""Idempotent synthetic opening detail and reconciliation."""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.models import OpeningReceivable
from enterprisesim.manufacturing.models import CustomerProfile
from enterprisesim.models import Company, Customer
from enterprisesim.reports import trial_balance
from enterprisesim.seed import OPENING_REFERENCE, _ensure

OPENING_DATE = date(2021, 1, 1)


def opening_control(session: Session, company_id: int) -> Decimal:
    rows = trial_balance(session, company_id, as_of=OPENING_DATE, reference=OPENING_REFERENCE)
    matches = [r for r in rows if r.code == "1100"]
    if len(matches) != 1:
        raise ValueError("opening journal must contain trade receivables control account 1100")
    return matches[0].debit - matches[0].credit


def reconcile_opening(session: Session, company_name: str) -> dict[str, object]:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    rows = session.scalars(select(OpeningReceivable).where(OpeningReceivable.company_id == company.id)).all()
    control = opening_control(session, company.id)
    total = sum((row.carrying_gbp for row in rows), Decimal(0))
    return {"as_of": OPENING_DATE.isoformat(), "control_gbp": str(control), "subledger_gbp": str(total),
            "difference_gbp": str(control - total), "count": len(rows), "reconciled": total == control}


def seed_opening_receivables(session: Session, company_name: str) -> None:
    """Allocate exactly 12m GBP by reference demand weight, with largest-remainder rounding."""
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        control = opening_control(session, company.id)
        if control != Decimal("12000000.00"):
            raise ValueError("opening trade receivables control differs from specified GBP 12m")
        customers = session.execute(select(Customer, CustomerProfile).join(CustomerProfile)
                                    .where(Customer.company_id == company.id).order_by(CustomerProfile.code)).all()
        if not customers or sum((p.demand_weight for _, p in customers), Decimal(0)) != 1:
            raise ValueError("customer weights must exist and sum to one")
        exact = [p.demand_weight * Decimal(1200000000) for _, p in customers]
        pence = [int(x) for x in exact]
        remainder = 1200000000 - sum(pence)
        order = sorted(range(len(customers)), key=lambda i: (-(exact[i] - pence[i]), customers[i][1].code))
        for i in order[:remainder]:
            pence[i] += 1
        if any(value <= 0 for value in pence):
            raise ValueError("customer weights create zero-valued opening invoices")
        existing = session.scalars(select(OpeningReceivable).where(OpeningReceivable.company_id == company.id)).all()
        expected_customer_ids = {customer.id for customer, _ in customers}
        if any(row.customer_id not in expected_customer_ids for row in existing):
            raise ValueError("unexpected existing opening receivable")
        for i, ((customer, profile), amount) in enumerate(zip(customers, pence)):
            invoice_date = date(2020, 10, 1) + timedelta(days=i % 90)
            due_date = invoice_date + timedelta(days=profile.payment_days)
            value = Decimal(amount) / Decimal(100)
            _ensure(session, OpeningReceivable, {"company_id": company.id, "customer_id": customer.id}, {
                "reference": f"LEGACY-{profile.code}", "invoice_date": invoice_date, "due_date": due_date,
                "currency_code": "GBP", "original_amount": value, "outstanding_amount": value,
                "carrying_gbp": value, "risk": profile.risk, "provenance": "synthetic pre-2021 opening",
            })
        session.flush()
        if not reconcile_opening(session, company_name)["reconciled"]:
            raise ValueError("opening receivables do not reconcile")
