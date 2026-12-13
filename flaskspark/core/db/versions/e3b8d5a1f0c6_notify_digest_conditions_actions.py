"""notify digest, conditions, actions

Rules: what happens outside the window (outside, digest_time), conditions and per action a mode
(core_notify_rules.outside, digest_time, conditions, actions); the collected events (core_notify_digest); the key pair
of browser push (core_notify_keys); the actions of events that ran automatically (core_event_action_runs).

Revision ID: e3b8d5a1f0c6
Revises: c7e2a9f4d1b8
Create Date: 2026-12-13 22:00:00

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "e3b8d5a1f0c6"
down_revision = "c7e2a9f4d1b8"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("core_notify_rules", schema=None) as batch_op:
        batch_op.add_column(sa.Column("outside", sa.String(length=8), nullable=False, server_default="drop"))
        batch_op.add_column(sa.Column("digest_time", sa.String(length=5), nullable=True))
        batch_op.add_column(sa.Column("conditions", sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
        batch_op.add_column(sa.Column("actions", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))

    op.create_table(
        "core_notify_digest",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("rule_id", sa.Integer(), nullable=True),
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("resolved", sa.Boolean(), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.Column("due", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("core_notify_digest", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_notify_digest_channel_id"), ["channel_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_notify_digest_due"), ["due"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_notify_digest_user_id"), ["user_id"], unique=False)

    op.create_table(
        "core_notify_keys",
        sa.Column("name", sa.String(length=32), nullable=False),
        sa.Column("public", sa.Text(), nullable=False),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column("created", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )

    op.create_table(
        "core_event_action_runs",
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("rule_id", sa.Integer(), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=True),
        sa.Column("result", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("event_id", "action"),
    )


def downgrade():
    op.drop_table("core_event_action_runs")
    op.drop_table("core_notify_keys")
    with op.batch_alter_table("core_notify_digest", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_notify_digest_user_id"))
        batch_op.drop_index(batch_op.f("ix_core_notify_digest_due"))
        batch_op.drop_index(batch_op.f("ix_core_notify_digest_channel_id"))
    op.drop_table("core_notify_digest")
    with op.batch_alter_table("core_notify_rules", schema=None) as batch_op:
        batch_op.drop_column("actions")
        batch_op.drop_column("conditions")
        batch_op.drop_column("digest_time")
        batch_op.drop_column("outside")
