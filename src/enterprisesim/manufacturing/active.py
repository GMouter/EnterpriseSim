"""Select, freeze and verify a manufacturing design and cost policy."""

import hashlib
import json
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from enterprisesim.manufacturing.activation_models import ManufacturingRevision, ManufacturingSelection
from enterprisesim.manufacturing.design_comparison import compare_designs
from enterprisesim.manufacturing.design_config import DesignConfig, load_design_config
from enterprisesim.manufacturing.models import BomLine, BomVersion, CostCentre, FactoryProfile, Material, ProductProfile, RoutingOperation, WorkCentre, WorkforcePlan
from enterprisesim.manufacturing.reports import validate_master_data
from enterprisesim.models import Company, Facility, Product, ProductDivision


class CostPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(min_length=1, max_length=100)
    variable_machine_gbp_per_hour: Decimal = Field(ge=0, decimal_places=2)
    fixed_manufacturing_overhead_excluding_payroll_gbp: Decimal = Field(ge=0, decimal_places=2)
    annual_manufacturing_depreciation_gbp: Decimal = Field(ge=0, decimal_places=2)
    other_selling_admin_gbp: Decimal = Field(ge=0, decimal_places=2)
    normal_capacity_fraction: Decimal = Field(gt=0, le=1)


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    design_name: Literal["original", "hybrid"]
    design_config: DesignConfig
    cost_policy: CostPolicy


def load_policy(path: str | Path | None = None) -> CostPolicy:
    data = files("enterprisesim").joinpath("data", "manufacturing_cost_policy.json").read_text(encoding="utf-8") if path is None else Path(path).read_text(encoding="utf-8")
    return CostPolicy.model_validate_json(data)


def canonical(snapshot: Snapshot) -> str:
    return json.dumps(snapshot.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def master_fingerprint(session: Session, company_id: int) -> str:
    """Fingerprint source inputs; any edits require explicit reactivation."""
    factory_ids = list(session.scalars(select(FactoryProfile.facility_id).join(Facility)
                                       .where(Facility.company_id == company_id)))
    product_ids = list(session.scalars(select(Product.id).join(ProductDivision)
                                       .where(ProductDivision.company_id == company_id)))
    bom_ids = list(session.scalars(select(BomVersion.id).where(BomVersion.product_id.in_(product_ids))))
    centre_ids = list(session.scalars(select(WorkCentre.id).where(WorkCentre.facility_id.in_(factory_ids))))
    costcentre_ids = list(session.scalars(select(CostCentre.id).where(CostCentre.facility_id.in_(factory_ids))))
    material_ids = list(session.scalars(select(BomLine.material_id).where(BomLine.bom_id.in_(bom_ids))))
    selections = [
        (Company, Company.id == company_id),
        (ProductDivision, ProductDivision.company_id == company_id),
        (Product, Product.id.in_(product_ids)), (ProductProfile, ProductProfile.product_id.in_(product_ids)),
        (FactoryProfile, FactoryProfile.facility_id.in_(factory_ids)),
        (WorkCentre, WorkCentre.id.in_(centre_ids)), (RoutingOperation, RoutingOperation.product_id.in_(product_ids)),
        (BomVersion, BomVersion.id.in_(bom_ids)), (BomLine, BomLine.bom_id.in_(bom_ids)),
        (Material, Material.id.in_(material_ids)), (CostCentre, CostCentre.id.in_(costcentre_ids)),
        (WorkforcePlan, WorkforcePlan.cost_centre_id.in_(costcentre_ids)),
    ]
    result = {}
    for model, predicate in selections:
        rows = session.scalars(select(model).where(predicate)).all()
        values = []
        for row in rows:
            serialized = {}
            for column in model.__table__.columns:
                value = getattr(row, column.name)
                if (
                    model is BomLine
                    and column.name == "operation_sequence"
                    and value is None
                ):
                    continue
                serialized[column.name] = str(value)
            values.append(serialized)
        result[model.__tablename__] = sorted(values, key=lambda x: json.dumps(x, sort_keys=True))
    return digest(json.dumps(result, sort_keys=True, separators=(",", ":")))


def activate(session: Session, company_name: str, *, design: Literal["original", "hybrid"] = "hybrid",
             design_config: DesignConfig | None = None, policy: CostPolicy | None = None,
             replace: bool = False) -> dict:
    snapshot = Snapshot(design_name=design, design_config=design_config or load_design_config(),
                        cost_policy=policy or load_policy())
    content = canonical(snapshot)
    version = f"{snapshot.design_config.version}:{snapshot.cost_policy.version}:{design}"
    if len(version) > 100:
        raise ValueError("configuration version exceeds 100 characters")
    with session.begin():
        company = session.scalar(select(Company).where(Company.name == company_name))
        if company is None:
            raise ValueError("company not found")
        validate_master_data(session)
        if session.scalar(select(ProductProfile.product_id).where(ProductProfile.active.is_(False))) is not None:
            raise ValueError("all 25 product offerings must be active at activation")
        compare_designs(session, company_name, snapshot.design_config)
        master_hash = master_fingerprint(session, company.id)
        revision = session.scalar(select(ManufacturingRevision).where(
            ManufacturingRevision.company_id == company.id, ManufacturingRevision.version == version))
        if revision is None:
            revision = ManufacturingRevision(company_id=company.id, version=version, digest=digest(content),
                                             master_digest=master_hash, payload=content, design=design)
            session.add(revision)
            session.flush()
        elif revision.digest != digest(content) or revision.master_digest != master_hash or revision.payload != content:
            raise ValueError("version already exists with different content or master data; use a new version")
        selected = session.get(ManufacturingSelection, company.id)
        if selected is None:
            session.add(ManufacturingSelection(company_id=company.id, revision_id=revision.id))
        elif selected.revision_id != revision.id:
            if not replace:
                raise ValueError("another configuration is active; use explicit replace")
            selected.revision_id = revision.id
        return {"company": company_name, "version": version, "design": design,
                "sha256": revision.digest, "master_sha256": master_hash}


def resolve(session: Session, company_name: str) -> tuple[ManufacturingRevision, Snapshot]:
    company = session.scalar(select(Company).where(Company.name == company_name))
    if company is None:
        raise ValueError("company not found")
    selection = session.get(ManufacturingSelection, company.id)
    if selection is None:
        raise ValueError("no active manufacturing configuration; run activate-manufacturing")
    revision = session.get(ManufacturingRevision, selection.revision_id)
    if revision is None or revision.company_id != company.id or digest(revision.payload) != revision.digest:
        raise ValueError("active manufacturing revision is invalid")
    if master_fingerprint(session, company.id) != revision.master_digest:
        raise ValueError("manufacturing master data changed; activate a new version explicitly")
    snapshot = Snapshot.model_validate_json(revision.payload)
    if snapshot.design_name != revision.design:
        raise ValueError("active design metadata does not match snapshot")
    return revision, snapshot
