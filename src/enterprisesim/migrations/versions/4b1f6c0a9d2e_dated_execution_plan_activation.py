"""Add dated execution plan activation and supersession history.

Revision ID: 4b1f6c0a9d2e
Revises: d82c19f7a350
"""

from alembic import op
import sqlalchemy as sa

revision = "4b1f6c0a9d2e"
down_revision = "d82c19f7a350"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "execution_plan_revision_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "execution_run_id", sa.Integer(),
            sa.ForeignKey("manufacturing_execution_runs.id"), nullable=False,
        ),
        sa.Column(
            "plan_revision_id", sa.Integer(),
            sa.ForeignKey("execution_plan_revisions.id"), nullable=False,
        ),
        sa.Column("event_date", sa.Date(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("reason_code", sa.String(100), nullable=False),
        sa.CheckConstraint("sequence > 0", name="ck_execution_revision_event_sequence"),
        sa.CheckConstraint(
            "status IN ('active','superseded')",
            name="ck_execution_revision_event_status",
        ),
        sa.UniqueConstraint(
            "execution_run_id", "sequence",
            name="uq_execution_revision_event_sequence",
        ),
    )
    op.execute(
        "INSERT INTO execution_plan_revision_events "
        "(execution_run_id, plan_revision_id, event_date, sequence, status, reason_code) "
        "SELECT execution_run_id, id, effective_date, 1, 'active', 'initial_plan_activated' "
        "FROM execution_plan_revisions"
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT COUNT(*) FROM execution_plan_revisions WHERE revision_number > 1"
    )):
        raise RuntimeError("cannot downgrade while execution plan revisions have been created")
    op.drop_table("execution_plan_revision_events")
