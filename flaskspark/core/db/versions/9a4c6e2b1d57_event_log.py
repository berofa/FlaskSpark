"""event log

The tables of the event log (flaskspark.core.eventlog): core_events, core_event_severities, core_event_action_uses.

Revision ID: 9a4c6e2b1d57
Revises: 7d3f9a2c1e64
Create Date: 2026-12-13 14:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "9a4c6e2b1d57"
down_revision = "7d3f9a2c1e64"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "core_events",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.Column("last_ts", sa.Float(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("suggested", sa.String(length=16), nullable=False),
        sa.Column("key", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("links", sa.JSON(), nullable=False),
        sa.Column("actions", sa.JSON(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("area", sa.String(length=64), nullable=True),
        sa.Column("parent_id", sa.String(length=32), nullable=True),
        sa.Column("acknowledged_ts", sa.Float(), nullable=True),
        sa.Column("acknowledged_by", sa.Integer(), nullable=True),
        sa.Column("resolved_ts", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.create_index("ix_core_events_source_key", ["source", "key"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_area"), ["area"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_parent_id"), ["parent_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_status"), ["status"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_events_ts"), ["ts"], unique=False)

    op.create_table(
        "core_event_severities",
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("changed", sa.Float(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("source", "type"),
    )

    op.create_table(
        "core_event_action_uses",
        sa.Column("nonce", sa.String(length=32), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("used", sa.Float(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("nonce"),
    )
    with op.batch_alter_table("core_event_action_uses", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_event_action_uses_used"), ["used"], unique=False)


def downgrade():
    with op.batch_alter_table("core_event_action_uses", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_event_action_uses_used"))
    op.drop_table("core_event_action_uses")
    op.drop_table("core_event_severities")
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_events_ts"))
        batch_op.drop_index(batch_op.f("ix_core_events_status"))
        batch_op.drop_index(batch_op.f("ix_core_events_parent_id"))
        batch_op.drop_index(batch_op.f("ix_core_events_area"))
        batch_op.drop_index("ix_core_events_source_key")
    op.drop_table("core_events")
