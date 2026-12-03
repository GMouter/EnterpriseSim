"""commercial events and customer state projections

Revision ID: 2b93f2c0e751
Revises: f57ac81a6b3b
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "2b93f2c0e751"
down_revision: Union[str, None] = "f57ac81a6b3b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "commercial_event_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_run_id", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("config_version", sa.String(length=100), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.Column("config_json", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("event_seed", sa.Integer(), nullable=True),
        sa.CheckConstraint("mode IN ('explicit','stochastic')", name="ck_commercial_event_run_mode"),
        sa.CheckConstraint("event_seed IS NULL OR event_seed >= 0", name="ck_commercial_event_seed"),
        sa.ForeignKeyConstraint(["company_run_id"], ["company_simulation_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_run_id"),
    )
    op.create_table(
        "commercial_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_run_id", sa.Integer(), nullable=False),
        sa.Column("event_key", sa.String(length=100), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=True),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("region", sa.String(length=30), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("severity", sa.Numeric(precision=12, scale=4), nullable=False),
        sa.Column("parameters_json", sa.Text(), nullable=False),
        sa.Column("reason_code", sa.String(length=100), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("config_hash", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('customer_acquisition','customer_loss','customer_expansion',"
            "'customer_contraction','major_contract_award','contract_cancellation',"
            "'credit_deterioration','customer_insolvency','competitive_pressure',"
            "'relationship_improvement')",
            name="ck_commercial_event_type",
        ),
        sa.CheckConstraint("source IN ('stochastic','explicit')", name="ck_commercial_event_source"),
        sa.CheckConstraint("severity >= 0 AND (end_date IS NULL OR end_date >= effective_date)",
                           name="ck_commercial_event_dates_severity"),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["event_run_id"], ["commercial_event_runs.id"]),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_run_id", "event_key", name="uq_commercial_event_key"),
    )
    op.create_table(
        "customer_state_projections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_run_id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("activity_status", sa.String(length=20), nullable=False),
        sa.Column("demand_multiplier", sa.Numeric(precision=12, scale=6), nullable=False),
        sa.Column("relationship_delta", sa.Numeric(precision=12, scale=6), nullable=False),
        sa.Column("price_sensitivity_multiplier", sa.Numeric(precision=12, scale=6), nullable=False),
        sa.Column("credit_risk", sa.String(length=20), nullable=False),
        sa.Column("credit_restricted", sa.Boolean(), nullable=False),
        sa.CheckConstraint("sequence >= 0 AND demand_multiplier >= 0 AND price_sensitivity_multiplier >= 0",
                           name="ck_customer_state_multipliers"),
        sa.CheckConstraint("activity_status IN ('active','inactive')", name="ck_customer_state_activity"),
        sa.CheckConstraint("credit_risk IN ('low','medium','high')", name="ck_customer_state_risk"),
        sa.ForeignKeyConstraint(["company_run_id"], ["company_simulation_runs.id"]),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["event_id"], ["commercial_events.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_run_id", "customer_id", "effective_date", "sequence",
                            name="uq_customer_state_projection"),
    )
    op.create_table(
        "commercial_contract_demand",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_run_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("expected_quantity", sa.Float(), nullable=False),
        sa.CheckConstraint("expected_quantity >= 0", name="ck_contract_demand_quantity"),
        sa.ForeignKeyConstraint(["company_run_id"], ["company_simulation_runs.id"]),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["event_id"], ["commercial_events.id"]),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("company_run_id", "event_id", "month", name="uq_contract_demand_month"),
    )


def downgrade() -> None:
    op.drop_table("commercial_contract_demand")
    op.drop_table("customer_state_projections")
    op.drop_table("commercial_events")
    op.drop_table("commercial_event_runs")
