"""Connect production execution to inventory material custody.

Revision ID: 3a7f2c9d6e10
Revises: e4b7c1d9a630
"""

from alembic import op
import sqlalchemy as sa

from enterprisesim.money import MoneyType

revision = "3a7f2c9d6e10"
down_revision = "e4b7c1d9a630"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bom_lines",
        sa.Column("operation_sequence", sa.Integer(), nullable=True),
    )
    op.create_table(
        "production_material_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_run_id", sa.Integer(), nullable=False),
        sa.Column("production_order_id", sa.Integer(), nullable=False),
        sa.Column("requirement_id", sa.Integer(), nullable=False),
        sa.Column("inventory_item_id", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Integer(), nullable=True),
        sa.Column("outsourced_job_id", sa.Integer(), nullable=True),
        sa.Column("issue_event_id", sa.Integer(), nullable=True),
        sa.Column("inventory_movement_id", sa.Integer(), nullable=True),
        sa.Column("inventory_reservation_id", sa.Integer(), nullable=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(30), nullable=False),
        sa.Column("effective_at", sa.DateTime(), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(), nullable=False,
            server_default=sa.func.current_timestamp(),
        ),
        sa.Column("quantity", sa.Numeric(24, 6), nullable=False),
        sa.Column("unit", sa.String(20), nullable=False),
        sa.Column("carrying_value_gbp", MoneyType(), nullable=False),
        sa.Column("disposition", sa.String(20), nullable=True),
        sa.Column("source_reference", sa.String(120), nullable=True),
        sa.Column("idempotency_key", sa.String(120), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("reverses_event_id", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "sequence > 0", name="ck_production_material_event_sequence",
        ),
        sa.CheckConstraint(
            "event_type IN ('issued','consumed','returned','external_handoff',"
            "'external_return','external_consumed','reversal')",
            name="ck_production_material_event_type",
        ),
        sa.CheckConstraint(
            "quantity > 0 AND carrying_value_gbp >= 0",
            name="ck_production_material_event_amounts",
        ),
        sa.CheckConstraint(
            "disposition IS NULL OR disposition IN "
            "('serviceable','quarantined','accepted','rejected')",
            name="ck_production_material_event_disposition",
        ),
        sa.ForeignKeyConstraint(
            ["execution_run_id"], ["manufacturing_execution_runs.id"],
        ),
        sa.ForeignKeyConstraint(["production_order_id"], ["production_orders.id"]),
        sa.ForeignKeyConstraint(
            ["requirement_id"], ["production_material_requirements.id"],
        ),
        sa.ForeignKeyConstraint(["inventory_item_id"], ["inventory_items.id"]),
        sa.ForeignKeyConstraint(
            ["operation_id"], ["production_order_operations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["outsourced_job_id"], ["outsourced_processing_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["issue_event_id"], ["production_material_events.id"],
        ),
        sa.ForeignKeyConstraint(
            ["inventory_movement_id"], ["inventory_movements.id"],
        ),
        sa.ForeignKeyConstraint(
            ["inventory_reservation_id"], ["inventory_reservations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["reverses_event_id"], ["production_material_events.id"],
        ),
        sa.UniqueConstraint(
            "issue_event_id", "sequence",
            name="uq_production_material_event_sequence",
        ),
        sa.UniqueConstraint(
            "execution_run_id", "idempotency_key",
            name="uq_production_material_event_idempotency",
        ),
        sa.UniqueConstraint(
            "reverses_event_id",
            name="uq_production_material_event_reversal_target",
        ),
        sa.UniqueConstraint(
            "inventory_movement_id",
            name="uq_production_material_event_inventory_movement",
        ),
    )
    op.create_index(
        "ix_production_material_order_effective",
        "production_material_events",
        ["production_order_id", "effective_at"],
    )
    op.create_table(
        "production_operation_material_evidence",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_event_id", sa.Integer(), nullable=False),
        sa.Column("material_event_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["execution_event_id"],
            ["production_operation_execution_events.id"],
        ),
        sa.ForeignKeyConstraint(
            ["material_event_id"], ["production_material_events.id"],
        ),
        sa.UniqueConstraint(
            "execution_event_id", "material_event_id",
            name="uq_operation_material_evidence_link",
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    evidence_count = connection.scalar(sa.text(
        "SELECT COUNT(*) FROM production_material_events"
    ))
    mapping_count = connection.scalar(sa.text(
        "SELECT COUNT(*) FROM bom_lines WHERE operation_sequence IS NOT NULL"
    ))
    if evidence_count or mapping_count:
        raise RuntimeError(
            "cannot downgrade while manufacturing material events or BOM operation "
            "allocations exist"
        )
    op.drop_table("production_operation_material_evidence")
    op.drop_index(
        "ix_production_material_order_effective",
        table_name="production_material_events",
    )
    op.drop_table("production_material_events")
    op.drop_column("bom_lines", "operation_sequence")
