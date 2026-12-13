"""incidents, maintenance, topology

Incidents (flaskspark.core.eventlog.incidents): when an event's notification is due (core_events.notify_at: it waits
for the collection window), the check of a resolved one (verify_at, verify_state) and the maintenance it fell into
(maintenance_id). Maintenance windows (core_event_maintenance) and the dependencies of the subjects
(core_event_topology).

Revision ID: f1a6c3e8b2d4
Revises: e3b8d5a1f0c6
Create Date: 2026-12-14 10:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "f1a6c3e8b2d4"
down_revision = "e3b8d5a1f0c6"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.add_column(sa.Column("notify_at", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("verify_at", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("verify_state", sa.String(length=16), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("maintenance_id", sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f("ix_core_events_notify_at"), ["notify_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_verify_at"), ["verify_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_maintenance_id"), ["maintenance_id"], unique=False)

    op.create_table(
        "core_event_maintenance",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=False, server_default=""),
        sa.Column("starts", sa.Float(), nullable=False),
        sa.Column("ends", sa.Float(), nullable=False),
        sa.Column("ended", sa.Float(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("ended_by", sa.String(length=64), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_event_maintenance", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_event_maintenance_ended"), ["ended"], unique=False)

    op.create_table(
        "core_event_topology",
        sa.Column("child", sa.String(length=200), nullable=False),
        sa.Column("parent", sa.String(length=200), nullable=False),
        sa.Column("origin", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("updated", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("child", "parent"),
    )


def downgrade():
    op.drop_table("core_event_topology")
    with op.batch_alter_table("core_event_maintenance", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_event_maintenance_ended"))
    op.drop_table("core_event_maintenance")
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_events_maintenance_id"))
        batch_op.drop_index(batch_op.f("ix_core_events_verify_at"))
        batch_op.drop_index(batch_op.f("ix_core_events_notify_at"))
        batch_op.drop_column("maintenance_id")
        batch_op.drop_column("verify_state")
        batch_op.drop_column("verify_at")
        batch_op.drop_column("notify_at")
