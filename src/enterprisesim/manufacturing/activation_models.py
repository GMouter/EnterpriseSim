"""Immutable manufacturing configuration revisions and selected revision."""

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from enterprisesim.models import Base


class ManufacturingRevision(Base):
    __tablename__ = "manufacturing_revisions"
    __table_args__ = (UniqueConstraint("company_id", "version", name="uq_manufacturing_revision_version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    version: Mapped[str] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64))
    master_digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[str] = mapped_column(Text)
    design: Mapped[str] = mapped_column(String(20))


class ManufacturingSelection(Base):
    __tablename__ = "manufacturing_selections"
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), primary_key=True)
    revision_id: Mapped[int] = mapped_column(ForeignKey("manufacturing_revisions.id"), unique=True)


@event.listens_for(ManufacturingRevision, "before_update")
@event.listens_for(ManufacturingRevision, "before_delete")
def prevent_revision_mutation(mapper, connection, target):
    raise ValueError("manufacturing revisions are immutable")
