"""Add initial execution plan revisions.

Revision ID: d82c19f7a350
Revises: c13d7fe12a44
"""

from alembic import op
import sqlalchemy as sa

revision = "d82c19f7a350"
down_revision = "c13d7fe12a44"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "execution_plan_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("execution_run_id", sa.Integer(), sa.ForeignKey("manufacturing_execution_runs.id"), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("mrp_run_id", sa.Integer(), sa.ForeignKey("mrp_runs.id"), nullable=False),
        sa.Column("scheduling_run_id", sa.Integer(), sa.ForeignKey("production_schedule_runs.id"), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("predecessor_revision_id", sa.Integer(), sa.ForeignKey("execution_plan_revisions.id")),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.current_timestamp(), nullable=False),
        sa.Column("creation_source", sa.String(30), nullable=False),
        sa.UniqueConstraint("execution_run_id", "revision_number", name="uq_execution_plan_revision_number"),
        sa.CheckConstraint("revision_number > 0", name="ck_execution_plan_revision_number"),
    )
    op.execute(
        "INSERT INTO execution_plan_revisions "
        "(execution_run_id, revision_number, mrp_run_id, scheduling_run_id, effective_date, "
        "input_hash, creation_source) "
        "SELECT id, 1, mrp_run_id, scheduling_run_id, as_of_date, input_hash, 'migration_backfill' "
        "FROM manufacturing_execution_runs"
    )
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE production_orders ADD COLUMN plan_revision_id INTEGER "
            "REFERENCES execution_plan_revisions(id)"
        )
    else:
        op.add_column("production_orders", sa.Column("plan_revision_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            "fk_production_order_plan_revision", "production_orders", "execution_plan_revisions",
            ["plan_revision_id"], ["id"],
        )
    op.execute(
        "UPDATE production_orders SET plan_revision_id = "
        "(SELECT id FROM execution_plan_revisions "
        "WHERE execution_run_id = production_orders.execution_run_id AND revision_number = 1)"
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT COUNT(*) FROM execution_plan_revisions WHERE revision_number <> 1"
    )):
        raise RuntimeError("cannot downgrade execution plans with subsequent revisions")
    if connection.dialect.name == "sqlite":
        op.execute("ALTER TABLE production_orders DROP COLUMN plan_revision_id")
    else:
        op.drop_constraint("fk_production_order_plan_revision", "production_orders", type_="foreignkey")
        op.drop_column("production_orders", "plan_revision_id")
    op.drop_table("execution_plan_revisions")
