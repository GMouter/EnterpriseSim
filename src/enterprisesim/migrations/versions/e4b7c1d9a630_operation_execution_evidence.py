"""Add immutable operation-level execution evidence.

Revision ID: e4b7c1d9a630
Revises: 91d7a4c26b53
"""

from alembic import op
import sqlalchemy as sa

revision = "e4b7c1d9a630"
down_revision = "91d7a4c26b53"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outsourced_processing_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_run_id", sa.Integer(), nullable=False),
        sa.Column("production_order_id", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Integer(), nullable=False),
        sa.Column("supplier_id", sa.Integer(), nullable=False),
        sa.Column("purchase_order_line_id", sa.Integer(), nullable=True),
        sa.Column("external_reference", sa.String(120), nullable=False),
        sa.Column("authorized_input_quantity", sa.Numeric(24, 6), nullable=False),
        sa.Column("quantity_unit", sa.String(30), nullable=False),
        sa.Column("source", sa.String(60), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
        sa.CheckConstraint(
            "authorized_input_quantity > 0",
            name="ck_outsourced_job_authorized_quantity",
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"], ["manufacturing_execution_runs.id"],
        ),
        sa.ForeignKeyConstraint(["production_order_id"], ["production_orders.id"]),
        sa.ForeignKeyConstraint(["operation_id"], ["production_order_operations.id"]),
        sa.ForeignKeyConstraint(["supplier_id"], ["suppliers.id"]),
        sa.ForeignKeyConstraint(["purchase_order_line_id"], ["purchase_order_lines.id"]),
        sa.UniqueConstraint("operation_id", name="uq_outsourced_job_operation"),
        sa.UniqueConstraint(
            "execution_run_id", "external_reference",
            name="uq_outsourced_job_external_reference",
        ),
    )
    op.create_table(
        "production_operation_execution_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_run_id", sa.Integer(), nullable=False),
        sa.Column("production_order_id", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Integer(), nullable=False),
        sa.Column("plan_revision_id", sa.Integer(), nullable=False),
        sa.Column("outsourced_job_id", sa.Integer(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(30), nullable=False),
        sa.Column("effective_at", sa.DateTime(), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(), nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
        sa.Column("quantity", sa.Numeric(24, 6), nullable=True),
        sa.Column("quantity_unit", sa.String(30), nullable=True),
        sa.Column("quality_disposition", sa.String(20), nullable=True),
        sa.Column(
            "accepted_quantity", sa.Numeric(24, 6), nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "rejected_quantity", sa.Numeric(24, 6), nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("machine_hours", sa.Numeric(18, 6), nullable=True),
        sa.Column("labour_hours", sa.Numeric(18, 6), nullable=True),
        sa.Column("source", sa.String(60), nullable=False),
        sa.Column("source_reference", sa.String(120), nullable=True),
        sa.Column("idempotency_key", sa.String(120), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("reverses_event_id", sa.Integer(), nullable=True),
        sa.Column("detail_json", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "sequence > 0", name="ck_operation_execution_sequence",
        ),
        sa.CheckConstraint(
            "event_type IN ('started','progress','suspended','resumed','completed',"
            "'cancelled','quality_disposition','handoff','supplier_started','returned',"
            "'reversal')",
            name="ck_operation_execution_event_type",
        ),
        sa.CheckConstraint(
            "quantity IS NULL OR quantity >= 0",
            name="ck_operation_execution_quantity",
        ),
        sa.CheckConstraint(
            "accepted_quantity >= 0 AND rejected_quantity >= 0 "
            "AND machine_hours >= 0 AND labour_hours >= 0",
            name="ck_operation_execution_measurements",
        ),
        sa.CheckConstraint(
            "quality_disposition IS NULL OR quality_disposition IN ('accepted','rejected')",
            name="ck_operation_execution_quality_disposition",
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"], ["manufacturing_execution_runs.id"],
        ),
        sa.ForeignKeyConstraint(["production_order_id"], ["production_orders.id"]),
        sa.ForeignKeyConstraint(
            ["operation_id"], ["production_order_operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["plan_revision_id"], ["execution_plan_revisions.id"],
        ),
        sa.ForeignKeyConstraint(["outsourced_job_id"], ["outsourced_processing_jobs.id"]),
        sa.ForeignKeyConstraint(
            ["reverses_event_id"], ["production_operation_execution_events.id"],
        ),
        sa.UniqueConstraint(
            "operation_id", "sequence",
            name="uq_operation_execution_event_sequence",
        ),
        sa.UniqueConstraint(
            "execution_run_id", "idempotency_key",
            name="uq_operation_execution_event_idempotency",
        ),
    )
    op.create_index(
        "ix_operation_execution_run_effective",
        "production_operation_execution_events",
        ["execution_run_id", "effective_at"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    event_count = connection.scalar(sa.text(
        "SELECT COUNT(*) FROM production_operation_execution_events"
    ))
    job_count = connection.scalar(sa.text(
        "SELECT COUNT(*) FROM outsourced_processing_jobs"
    ))
    if event_count or job_count:
        raise RuntimeError(
            "cannot downgrade while manufacturing execution evidence exists"
        )
    op.drop_index(
        "ix_operation_execution_run_effective",
        table_name="production_operation_execution_events",
    )
    op.drop_table("production_operation_execution_events")
    op.drop_table("outsourced_processing_jobs")
