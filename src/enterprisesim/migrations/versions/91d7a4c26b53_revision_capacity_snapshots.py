"""Persist revision-aware scheduling capacity snapshots.

Revision ID: 91d7a4c26b53
Revises: 4b1f6c0a9d2e
"""

from alembic import op
import sqlalchemy as sa

revision = "91d7a4c26b53"
down_revision = "4b1f6c0a9d2e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE production_schedule_runs ADD COLUMN execution_run_id "
            "INTEGER REFERENCES manufacturing_execution_runs(id)"
        )
    else:
        op.add_column(
            "production_schedule_runs",
            sa.Column("execution_run_id", sa.Integer(), nullable=True),
        )
        op.create_foreign_key(
            "fk_schedule_run_execution_run",
            "production_schedule_runs",
            "manufacturing_execution_runs",
            ["execution_run_id"],
            ["id"],
        )
    op.add_column(
        "production_schedule_runs",
        sa.Column("capacity_snapshot_as_of", sa.Date(), nullable=True),
    )
    op.add_column(
        "production_schedule_runs",
        sa.Column("capacity_snapshot_json", sa.Text(), nullable=True),
    )
    op.add_column(
        "production_schedule_runs",
        sa.Column("capacity_snapshot_hash", sa.String(64), nullable=True),
    )
    op.add_column(
        "production_schedule_capacity_periods",
        sa.Column(
            "committed_hours",
            sa.Numeric(18, 6),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT COUNT(*) FROM production_schedule_runs "
        "WHERE execution_run_id IS NOT NULL"
    )):
        raise RuntimeError(
            "cannot downgrade while revision-aware capacity schedules exist"
        )
    op.drop_column("production_schedule_capacity_periods", "committed_hours")
    op.drop_column("production_schedule_runs", "capacity_snapshot_hash")
    op.drop_column("production_schedule_runs", "capacity_snapshot_json")
    op.drop_column("production_schedule_runs", "capacity_snapshot_as_of")
    if op.get_bind().dialect.name == "sqlite":
        op.execute("ALTER TABLE production_schedule_runs DROP COLUMN execution_run_id")
    else:
        op.drop_constraint(
            "fk_schedule_run_execution_run",
            "production_schedule_runs",
            type_="foreignkey",
        )
        op.drop_column("production_schedule_runs", "execution_run_id")
