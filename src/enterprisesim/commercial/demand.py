"""Reference allocation and reproducible, point-in-time purchase requests."""

import calendar
import hashlib
import json
import math
import calendar
from collections import defaultdict
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
from scipy.stats import poisson
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.commercial.demand_config import DemandConfig
from enterprisesim.commercial.demand_models import CompanySimulationRun, ExpectedDemand, PurchaseRequest
from enterprisesim.commercial.event_config import CommercialEventConfig, InjectedCommercialEvent
from enterprisesim.commercial.event_models import (
    CommercialEvent,
    CommercialEventRun,
    ContractDemand,
    CustomerStateProjection,
)
from enterprisesim.commercial.events import persist_event_scenario
from enterprisesim.economics.models import EconomicObservation
from enterprisesim.economics.store import get_run
from enterprisesim.manufacturing.active import digest, resolve
from enterprisesim.manufacturing.models import CustomerProfile, ProductProfile
from enterprisesim.models import Company, Customer, Product, ProductDivision

REGION_VARIABLE = {"UK": "uk_demand_index", "Europe": "europe_demand_index", "North America": "us_demand_index"}


@dataclass(frozen=True)
class Reference:
    customer_id: int
    customer_code: str
    product_id: int
    sku: str
    division: str
    region: str
    facility_id: int | None
    product_type: str
    unit: str
    price: Decimal
    annual_value: float
    customer_sensitivity: float
    product_sensitivity: float
    seasonality: str
    lead_days: int


def canonical_config(config: DemandConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def customer_fingerprint(session: Session, company_id: int) -> str:
    rows = session.execute(select(Customer, CustomerProfile).join(CustomerProfile)
                           .where(Customer.company_id == company_id).order_by(Customer.id)).all()
    data = []
    for customer, profile in rows:
        data.append([{c.name: str(getattr(obj, c.name)) for c in obj.__table__.columns} for obj in (customer, profile)])
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":")))


def reference_profiles(session: Session, company_name: str, config: DemandConfig) -> list[Reference]:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    customers = session.execute(select(Customer, CustomerProfile).join(CustomerProfile)
                                .where(Customer.company_id == company.id).order_by(CustomerProfile.code)).all()
    products = session.execute(select(Product, ProductProfile, ProductDivision).join(ProductProfile)
                               .join(ProductDivision).where(ProductDivision.company_id == company.id,
                                                            ProductProfile.active.is_(True))
                               .order_by(ProductProfile.sku)).all()
    if not customers or not products:
        raise ValueError("customer and product planning masters are required")
    division_names = {d.name for _, _, d in products}
    if any(c.preference not in division_names or c.region not in REGION_VARIABLE or c.demand_weight <= 0 or c.economic_sensitivity < 0 for _, c in customers):
        raise ValueError("invalid customer region, preference, weight or sensitivity")
    if any(p.seasonality not in config.seasonality or p.demand_sensitivity < 0 or p.selling_price <= 0 for _, p, _ in products):
        raise ValueError("invalid product seasonality, sensitivity or price")
    unknown_skus = set(config.product_mean_order_size) - {p.sku for _, p, _ in products}
    if unknown_skus:
        raise ValueError(f"unknown product order-size assumptions: {sorted(unknown_skus)}")
    target_total = float(company.annual_revenue_target)
    divisions = {d.name: float(d.annual_revenue_target) for _, _, d in products}
    if abs(sum(divisions.values()) - target_total) > .01:
        raise ValueError("division revenue targets do not reconcile")
    counts = {name: sum(1 for _, _, d in products if d.name == name) for name in divisions}
    product_exposures = []
    for _, profile, _ in products:
        exposure = {}
        for part in profile.regional_exposure.split(";"):
            try:
                region, percentage = part.strip().rsplit(" ", 1)
                if not percentage.endswith("%") or region in exposure:
                    raise ValueError("invalid or duplicate regional percentage")
                exposure[region] = float(percentage.removesuffix("%")) / 100
            except ValueError as exc:
                raise ValueError(f"invalid regional exposure for {profile.sku}") from exc
        if set(exposure) != set(REGION_VARIABLE) or any(not math.isfinite(v) or v < 0 for v in exposure.values()) or abs(sum(exposure.values()) - 1) > 1e-9:
            raise ValueError(f"invalid regional exposure for {profile.sku}")
        product_exposures.append(exposure)
    output = []
    for region, share in config.regional_targets.items():
        group = [(customer, profile) for customer, profile in customers if profile.region == region]
        weight = sum(float(p.demand_weight) for _, p in group)
        if not group or abs(weight - share) > 1e-8:
            raise ValueError(f"customer demand weights conflict with regional target: {region}")
        row_targets = np.array([target_total * float(p.demand_weight) for _, p in group])
        col_targets = np.array([divisions[d.name] / counts[d.name] * product_exposures[i][region]
                                for i, (_, _, d) in enumerate(products)])
        if abs(col_targets.sum() - target_total * share) > .01:
            raise ValueError(f"product regional exposures conflict with regional target: {region}")
        # Preferences are affinities, not exclusive eligibility; no customer-product
        # eligibility master exists. A zero exposure is a structural zero.
        matrix = np.array([[float(c.demand_weight) * (config.preference_multiplier if c.preference == d.name else 1)
                            for _, _, d in products] for _, c in group]) * (col_targets > 0)
        for _ in range(10000):
            sums = matrix.sum(axis=1)
            if np.any((sums == 0) & (row_targets > 0)):
                raise ValueError(f"customer-product allocation infeasible in {region}")
            matrix *= (row_targets / sums)[:, None]
            sums = matrix.sum(axis=0)
            matrix *= np.divide(col_targets, sums, out=np.zeros_like(sums), where=sums != 0)[None, :]
            if np.max(np.abs(matrix.sum(axis=1) - row_targets)) < 1e-6:
                break
        else:
            raise ValueError(f"customer-product allocation did not converge in {region}")
        for i, (_, c) in enumerate(group):
            for j, (product, profile, division) in enumerate(products):
                if matrix[i, j] <= 0:
                    continue
                output.append(Reference(c.customer_id, c.code, product.id, profile.sku, division.name,
                                        region, profile.facility_id, profile.product_type, profile.unit,
                                        profile.selling_price, float(matrix[i, j]), float(c.economic_sensitivity),
                                        float(profile.demand_sensitivity), profile.seasonality, profile.lead_days))
    return output


def reference_summary(profiles: list[Reference]) -> dict:
    result = {"total_gbp": 0.0, "division_gbp": {}, "region_gbp": {}, "profile_count": len(profiles)}
    for row in profiles:
        result["total_gbp"] += row.annual_value
        for key, name in (("division_gbp", row.division), ("region_gbp", row.region)):
            result[key][name] = result[key].get(name, 0) + row.annual_value
    return result


def selected_months(start: date, end: date) -> list[date]:
    if start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1] or start > end:
        raise ValueError("demand runs must cover complete months (first through last day)")
    result = []
    current = start
    while current <= end:
        result.append(current)
        current = date(current.year + (current.month == 12), 1 if current.month == 12 else current.month + 1, 1)
    return result


def economic_path(session: Session, run_name: str, dates: list[date]) -> tuple[dict[date, dict[str, float]], str]:
    run = get_run(session, run_name)
    observations = session.scalars(select(EconomicObservation).where(
        EconomicObservation.run_id == run.id, EconomicObservation.month.in_(dates),
        EconomicObservation.variable_code.in_(list(REGION_VARIABLE.values())))
        .order_by(EconomicObservation.month, EconomicObservation.variable_code)).all()
    path: dict[date, dict[str, float]] = {when: {} for when in dates}
    fingerprint = []
    for obs in observations:
        if obs.observation_date > obs.month or (obs.release_date is not None and obs.release_date > obs.month):
            raise ValueError(f"economic observation unavailable at {obs.month}: {obs.variable_code}")
        if run.mode == "historical" and obs.release_date is None:
            raise ValueError("historical observations require a release date")
        if not math.isfinite(obs.value) or obs.value <= 0:
            raise ValueError("industrial demand indices must be finite and positive")
        path[obs.month][obs.variable_code] = obs.value
        fingerprint.append([obs.month.isoformat(), obs.variable_code, obs.value, obs.observation_date.isoformat(),
                            obs.release_date.isoformat() if obs.release_date else None, obs.classification,
                            obs.source, obs.source_unit, obs.transformation])
    for when, values in path.items():
        if set(values) != set(REGION_VARIABLE.values()):
            raise ValueError(f"missing industrial demand index at {when}")
    return path, digest(json.dumps({"run": run.name, "mode": run.mode, "seed": run.seed,
                                    "config": run.config_json, "observations": fingerprint}, sort_keys=True))


def expected_quantity(profile: Reference, month: date, index: float, config: DemandConfig) -> float:
    factors = config.seasonality[profile.seasonality]
    seasonal = factors[month.month - 1] / sum(factors)
    sensitivity = profile.customer_sensitivity * profile.product_sensitivity
    try:
        result = profile.annual_value / float(profile.price) * seasonal * (index / 100) ** sensitivity
    except OverflowError as exc:
        raise ValueError("economic sensitivity produces non-finite demand") from exc
    if not math.isfinite(result):
        raise ValueError("economic sensitivity produces non-finite demand")
    return result


def random_stream(seed: int, customer: str, sku: str, month: date) -> np.random.Generator:
    key = f"demand-v1|{seed}|{customer}|{sku}|{month.isoformat()}".encode()
    return np.random.default_rng(int.from_bytes(hashlib.sha256(key).digest()[:16], "big"))


def requests_for(
    profile: Reference,
    month: date,
    expected: float,
    seed: int,
    config: DemandConfig,
    eligible_dates: list[date] | None = None,
) -> list[tuple[date, int]]:
    mean = config.product_mean_order_size.get(profile.sku, config.mean_order_size[profile.product_type])
    rng = random_stream(seed, profile.customer_code, profile.sku, month)
    arrival_uniform = max(rng.random(), np.nextafter(0.0, 1.0))
    count = int(poisson.ppf(arrival_uniform, expected / mean))
    if count > config.max_requests_per_pair_month:
        raise ValueError("request count exceeds configured safety limit")
    # Separate draw arrays by purpose so paired scenarios share the prefix of
    # individual request sizes and dates even when the arrival count differs.
    size_rng = random_stream(seed, profile.customer_code, profile.sku + ":sizes", month)
    date_rng = random_stream(seed, profile.customer_code, profile.sku + ":dates", month)
    sizes = size_rng.geometric(1 / mean, count)
    if eligible_dates is None:
        days = date_rng.integers(0, calendar.monthrange(month.year, month.month)[1], count)
        dates = [month + timedelta(days=int(day)) for day in days]
    elif eligible_dates:
        indices = date_rng.integers(0, len(eligible_dates), count)
        dates = [eligible_dates[int(index)] for index in indices]
    else:
        dates = []
        sizes = []
    return list(zip(dates, (int(size) for size in sizes)))


def _projection_state_at(projections: list[CustomerStateProjection], when: date) -> dict:
    keys = [(row.effective_date, row.sequence, row.id) for row in projections]
    index = bisect_right(keys, (when, 2147483647, 2147483647)) - 1
    if index < 0:
        return {"activity_status": "active", "demand_multiplier": Decimal(1)}
    row = projections[index]
    return {"activity_status": row.activity_status, "demand_multiplier": row.demand_multiplier}


def simulate_demand(session: Session, company_name: str, economic_name: str, run_name: str,
                    start: date, end: date, seed: int, config: DemandConfig,
                    injected_events: list[InjectedCommercialEvent] | None = None,
                    event_seed: int | None = None,
                    event_config: CommercialEventConfig | None = None) -> int:
    if not run_name.strip() or len(run_name) > 100 or seed < 0 or seed > 2147483647:
        raise ValueError("invalid run name or seed")
    dates = selected_months(start, end)
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        revision, _ = resolve(session, company_name)
        economic = get_run(session, economic_name)
        path, economic_hash = economic_path(session, economic_name, dates)
        profiles = reference_profiles(session, company_name, config)
        if session.scalar(select(CompanySimulationRun.id).where(CompanySimulationRun.name == run_name)) is not None:
            raise ValueError("company run name already exists")
        config_json = canonical_config(config)
        run = CompanySimulationRun(name=run_name, company_id=company.id, economic_run_id=economic.id,
                                   manufacturing_revision_id=revision.id, manufacturing_version=revision.version,
                                   manufacturing_hash=revision.digest, master_hash=customer_fingerprint(session, company.id),
                                   economic_hash=economic_hash, configuration_hash=digest(config_json),
                                   configuration_json=config_json, start_date=start, end_date=end, seed=seed, status="completed")
        session.add(run)
        session.flush()
        run_id = run.id
        event_run_id = None
        if injected_events is not None or event_seed is not None:
            from enterprisesim.commercial.event_config import load_commercial_event_config
            from enterprisesim.models import Customer, Product

            event_customers = session.execute(
                select(Customer, CustomerProfile)
                .join(CustomerProfile, CustomerProfile.customer_id == Customer.id)
                .where(Customer.company_id == company.id)
                .order_by(CustomerProfile.code)
            ).all()
            event_products = session.execute(
                select(Product, ProductProfile)
                .join(ProductProfile, ProductProfile.product_id == Product.id)
                .where(ProductProfile.active.is_(True))
                .order_by(ProductProfile.sku)
            ).all()
            selected_event_config = event_config or load_commercial_event_config()
            event_run, _ = persist_event_scenario(
                session, run, event_customers, event_products,
                injected_events or [], event_seed, selected_event_config,
            )
            event_run_id = event_run.id
        projections_by_customer: dict[int, list[CustomerStateProjection]] = defaultdict(list)
        if event_run_id is not None:
            for projection in session.scalars(
                select(CustomerStateProjection)
                .where(CustomerStateProjection.company_run_id == run_id)
                .order_by(CustomerStateProjection.customer_id, CustomerStateProjection.effective_date,
                          CustomerStateProjection.sequence, CustomerStateProjection.id)
            ):
                projections_by_customer[projection.customer_id].append(projection)
        reference_by_pair = {(row.customer_id, row.product_id): row for row in profiles}
        for month in dates:
            for profile in profiles:
                baseline_expected = expected_quantity(
                    profile, month, path[month][REGION_VARIABLE[profile.region]], config)
                active_dates = None
                expected = baseline_expected
                if event_run_id is not None:
                    month_days = calendar.monthrange(month.year, month.month)[1]
                    projections = projections_by_customer.get(profile.customer_id, [])
                    active_dates = []
                    weighted_days = 0.0
                    for day_number in range(1, month_days + 1):
                        day = date(month.year, month.month, day_number)
                        state = _projection_state_at(projections, day)
                        if state["activity_status"] == "active":
                            active_dates.append(day)
                            weighted_days += float(state["demand_multiplier"])
                    expected = baseline_expected * weighted_days / month_days
                if not math.isfinite(expected):
                    raise ValueError("expected demand is not finite")
                session.add(ExpectedDemand(run_id=run_id, customer_id=profile.customer_id, product_id=profile.product_id,
                                           month=month, expected_quantity=expected, reference_price=profile.price))
                requests = requests_for(profile, month, expected, seed, config, active_dates)
                for number, (request_date, quantity) in enumerate(requests, 1):
                    ref = f"{month:%Y%m}-{profile.customer_code}-{profile.sku}-{number:06d}"
                    session.add(PurchaseRequest(run_id=run_id, reference=ref, customer_id=profile.customer_id,
                                                product_id=profile.product_id, request_date=request_date,
                                                delivery_date=request_date + timedelta(days=profile.lead_days),
                                                quantity=quantity, reference_price=profile.price,
                                                reference_value=profile.price * quantity))
        if event_run_id is not None:
            event_run = session.get(CommercialEventRun, event_run_id)
            if event_run is None:
                raise ValueError("commercial event run was not persisted")
            event_records = session.scalars(select(CommercialEvent).where(
                CommercialEvent.event_run_id == event_run.id)).all()
            awards = {event.event_key: event for event in event_records
                      if event.event_type == "major_contract_award"}
            cancellations: dict[str, date] = {}
            for event in event_records:
                if event.event_type == "contract_cancellation":
                    key = str(json.loads(event.parameters_json)["contract_event_id"])
                    cancellations[key] = min(cancellations.get(key, event.effective_date), event.effective_date)
            profiles_by_customer = {row.customer_id: row for row in profiles}
            for event_key, award in awards.items():
                if award.customer_id is None or award.product_id is None:
                    raise ValueError("contract award requires a customer and product")
                customer_profile = profiles_by_customer.get(award.customer_id)
                reference = reference_by_pair.get((award.customer_id, award.product_id))
                if customer_profile is None or reference is None:
                    raise ValueError("contract award customer-product pair is not demand eligible")
                params = json.loads(award.parameters_json)
                monthly_quantity = float(params["monthly_quantity"])
                last_date = min(award.end_date or end, cancellations.get(event_key, end + timedelta(days=1)) - timedelta(days=1))
                for month in dates:
                    month_last = month + timedelta(days=calendar.monthrange(month.year, month.month)[1] - 1)
                    window_start = max(month, award.effective_date)
                    window_end = min(month_last, last_date)
                    if window_start > window_end:
                        continue
                    days = 0
                    projections = projections_by_customer.get(award.customer_id, [])
                    for day_number in range((window_end - window_start).days + 1):
                        day = window_start + timedelta(days=day_number)
                        if event_run_id is None or _projection_state_at(projections, day)["activity_status"] == "active":
                            days += 1
                    fraction = days / calendar.monthrange(month.year, month.month)[1]
                    expected_contract_quantity = monthly_quantity * fraction
                    session.add(ContractDemand(
                        company_run_id=run_id, event_id=award.id, customer_id=award.customer_id,
                        product_id=award.product_id, month=month,
                        expected_quantity=expected_contract_quantity,
                    ))
                    quantity = int(Decimal(str(expected_contract_quantity)).quantize(Decimal("1")))
                    if quantity <= 0:
                        continue
                    request_date = max(month, award.effective_date)
                    product_profile = session.get(ProductProfile, award.product_id)
                    if product_profile is None:
                        raise ValueError("contract award product profile is missing")
                    customer_profile_row = session.get(CustomerProfile, award.customer_id)
                    if customer_profile_row is None:
                        raise ValueError("contract award customer profile is missing")
                    ref = f"{month:%Y%m}-{customer_profile_row.code}-{reference.sku}-CONTRACT-{event_key}"
                    session.add(PurchaseRequest(
                        run_id=run_id, reference=ref, customer_id=award.customer_id,
                        product_id=award.product_id, request_date=request_date,
                        delivery_date=request_date + timedelta(days=product_profile.lead_days),
                        quantity=quantity, reference_price=reference.price,
                        reference_value=reference.price * quantity,
                    ))
        return run_id
