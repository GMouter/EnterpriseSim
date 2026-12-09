"""Persist MRP's dated production commitment input.

Revision ID: c13d7fe12a44
Revises: f864417c67bd
"""

from alembic import op
import sqlalchemy as sa

revision = "c13d7fe12a44"
down_revision = "f864417c67bd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mrp_commitment_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("mrp_run_id", sa.Integer(), sa.ForeignKey("mrp_runs.id"), nullable=False, unique=True),
        sa.Column("execution_run_id", sa.Integer(), sa.ForeignKey("manufacturing_execution_runs.id"), nullable=False),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("mrp_commitment_snapshots")
