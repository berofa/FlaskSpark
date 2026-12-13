"""notify subscriptions

The users' own notification channels and their rules for the event log (flaskspark.core.eventlog.subscriptions):
core_notify_channels, core_notify_rules, core_notify_sent.

Revision ID: b4d81f6c2e93
Revises: 9a4c6e2b1d57
Create Date: 2026-12-13 18:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "b4d81f6c2e93"
down_revision = "9a4c6e2b1d57"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "core_notify_channels",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("secret", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("tested", sa.Float(), nullable=True),
        sa.Column("test_error", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_notify_channels", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_notify_channels_user_id"), ["user_id"], unique=False)

    op.create_table(
        "core_notify_rules",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=True),
        sa.Column("type", sa.String(length=64), nullable=True),
        sa.Column("subject", sa.String(length=200), nullable=True),
        sa.Column("channels", sa.JSON(), nullable=False),
        sa.Column("days", sa.JSON(), nullable=False),
        sa.Column("start", sa.String(length=5), nullable=True),
        sa.Column("end", sa.String(length=5), nullable=True),
        sa.Column("resolved", sa.Boolean(), nullable=False),
        sa.Column("throttle_minutes", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_notify_rules", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_notify_rules_user_id"), ["user_id"], unique=False)

    op.create_table(
        "core_notify_sent",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("throttle_key", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_notify_sent", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_notify_sent_event_id"), ["event_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_notify_sent_ts"), ["ts"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_notify_sent_user_id"), ["user_id"], unique=False)


def downgrade():
    with op.batch_alter_table("core_notify_sent", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_notify_sent_user_id"))
        batch_op.drop_index(batch_op.f("ix_core_notify_sent_ts"))
        batch_op.drop_index(batch_op.f("ix_core_notify_sent_event_id"))
    op.drop_table("core_notify_sent")
    with op.batch_alter_table("core_notify_rules", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_notify_rules_user_id"))
    op.drop_table("core_notify_rules")
    with op.batch_alter_table("core_notify_channels", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_notify_channels_user_id"))
    op.drop_table("core_notify_channels")
