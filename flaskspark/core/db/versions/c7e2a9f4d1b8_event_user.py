"""event user

Events that belong to one user (flaskspark.core.eventlog.Event.user_id): core_events.user_id with an index.

Revision ID: c7e2a9f4d1b8
Revises: b4d81f6c2e93
Create Date: 2026-12-13 20:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c7e2a9f4d1b8"
down_revision = "b4d81f6c2e93"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.add_column(sa.Column("user_id", sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f("ix_core_events_user_id"), ["user_id"], unique=False)


def downgrade():
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_events_user_id"))
        batch_op.drop_column("user_id")
