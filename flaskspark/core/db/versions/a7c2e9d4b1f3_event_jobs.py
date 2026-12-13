"""event jobs

The schedules of the jobs whose runs are events (flaskspark.core.eventlog.jobs): a run missing is reported.

Revision ID: a7c2e9d4b1f3
Revises: f1a6c3e8b2d4
Create Date: 2026-12-13 21:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "a7c2e9d4b1f3"
down_revision = "f1a6c3e8b2d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "core_event_jobs",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("schedule", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("grace_minutes", sa.Integer(), nullable=True),
        sa.Column("label", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("updated", sa.Float(), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("source", "subject"),
    )


def downgrade():
    op.drop_table("core_event_jobs")
