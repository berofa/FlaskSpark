"""monitor objects

The monitored objects (flaskspark.core.eventlog.objects, #11): core_monitor_objects and their dependencies
core_monitor_links; the events get their object (core_events.object_id). The dependencies of core_event_topology become
objects and links (origin: the provider), the schedules of core_event_jobs objects of the kind "job" with a check
"schedule"; both tables go. An event's object: the one whose key is its subject (lower case, trimmed).

Revision ID: b8e1d4c7a2f5
Revises: a7c2e9d4b1f3
Create Date: 2026-12-15 09:00:00

"""
import json
import time

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "b8e1d4c7a2f5"
down_revision = "a7c2e9d4b1f3"
branch_labels = None
depends_on = None


def _key(text) -> str:
    return str(text or "").strip().lower()[:200]


def upgrade():
    op.create_table(
        "core_monitor_objects",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("key", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("name", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("checks", sa.JSON(), nullable=False),
        sa.Column("origin", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("adopted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("seen", sa.Float(), nullable=True),
        sa.Column("created", sa.Float(), nullable=False),
        sa.Column("updated", sa.Float(), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )
    with op.batch_alter_table("core_monitor_objects", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_monitor_objects_kind"), ["kind"], unique=False)
        batch_op.create_index(batch_op.f("ix_core_monitor_objects_origin"), ["origin"], unique=False)
    op.create_table(
        "core_monitor_links",
        sa.Column("child_id", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=False),
        sa.Column("origin", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("child_id", "parent_id", "origin"),
    )
    with op.batch_alter_table("core_monitor_links", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_core_monitor_links_parent_id"), ["parent_id"], unique=False)
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.add_column(sa.Column("object_id", sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f("ix_core_events_object_id"), ["object_id"], unique=False)

    _move_rows(op.get_bind())

    op.drop_table("core_event_topology")
    op.drop_table("core_event_jobs")


def _move_rows(con) -> None:
    """core_event_topology and core_event_jobs into the directory; the events' objects."""
    now = time.time()
    objects = sa.table("core_monitor_objects", sa.column("id"), sa.column("key"), sa.column("kind"),
                       sa.column("name"), sa.column("checks", sa.JSON), sa.column("origin"), sa.column("adopted"),
                       sa.column("active"), sa.column("seen"), sa.column("created"), sa.column("updated"),
                       sa.column("updated_by"))
    links = sa.table("core_monitor_links", sa.column("child_id"), sa.column("parent_id"), sa.column("origin"))
    ids: dict[str, int] = {}

    def object_id(key: str, kind: str = "", name: str = "", origin: str = "", checks: dict | None = None,
                  by: str = "") -> int:
        if key in ids:
            return ids[key]
        con.execute(objects.insert().values(
            key=key, kind=kind, name=name or key, checks=checks or {}, origin=origin, adopted=False, active=True,
            seen=now if origin else None, created=now, updated=now, updated_by=by))
        ids[key] = con.execute(sa.select(objects.c.id).where(objects.c.key == key)).scalar()
        return ids[key]

    edges = set()
    for child, parent, origin in con.execute(sa.text("SELECT child, parent, origin FROM core_event_topology")):
        c, p = _key(child), _key(parent)
        if c and p and c != p:
            edges.add((object_id(c, origin=origin or ""), object_id(p, origin=origin or ""), origin or ""))
    for child_id, parent_id, origin in sorted(edges):
        con.execute(links.insert().values(child_id=child_id, parent_id=parent_id, origin=origin))

    jobs = con.execute(sa.text("SELECT source, subject, schedule, grace_minutes, label, updated, updated_by "
                               "FROM core_event_jobs")).all()
    for source, subject, schedule, grace, label, updated, by in jobs:
        key = _key(subject)
        if not key:
            continue
        check = {"enabled": bool(schedule), "source": source, "schedule": schedule or "", "grace_minutes": grace,
                 "since": updated}
        if key in ids:  # a dependency of the same name: the job's check joins it
            row = con.execute(sa.select(objects.c.checks).where(objects.c.id == ids[key])).scalar()
            row = row if isinstance(row, dict) else json.loads(row or "{}")
            con.execute(objects.update().where(objects.c.id == ids[key]).values(
                checks={**row, "schedule": check}, name=label or key))
        else:
            object_id(key, kind="job", name=label or key, checks={"schedule": check}, by=by or "")

    for key, oid in ids.items():
        con.execute(sa.text("UPDATE core_events SET object_id = :oid WHERE lower(trim(subject)) = :key")
                    .bindparams(oid=oid, key=key))


def downgrade():
    op.create_table(
        "core_event_topology",
        sa.Column("child", sa.String(length=200), nullable=False),
        sa.Column("parent", sa.String(length=200), nullable=False),
        sa.Column("origin", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("updated", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("child", "parent"),
    )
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
    con = op.get_bind()
    now = time.time()
    keys = dict(con.execute(sa.text("SELECT id, key FROM core_monitor_objects")).all())
    seen = set()
    for child_id, parent_id, origin in con.execute(sa.text("SELECT child_id, parent_id, origin FROM core_monitor_links")):
        pair = (keys.get(child_id), keys.get(parent_id))
        if None in pair or pair in seen:
            continue
        seen.add(pair)
        con.execute(sa.text("INSERT INTO core_event_topology (child, parent, origin, updated) VALUES (:c, :p, :o, :u)")
                    .bindparams(c=pair[0], p=pair[1], o=origin, u=now))
    for key, name, checks, by in con.execute(sa.text("SELECT key, name, checks, updated_by FROM core_monitor_objects")):
        checks = checks if isinstance(checks, dict) else json.loads(checks or "{}")
        job = checks.get("schedule")
        if not job:
            continue
        con.execute(sa.text("INSERT INTO core_event_jobs (source, subject, schedule, grace_minutes, label, updated, "
                            "updated_by) VALUES (:s, :k, :sch, :g, :l, :u, :b)")
                    .bindparams(s=job.get("source") or "", k=key, sch=job.get("schedule") or "",
                                g=job.get("grace_minutes"), l="" if name == key else name, u=job.get("since") or now,
                                b=by or ""))
    with op.batch_alter_table("core_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_events_object_id"))
        batch_op.drop_column("object_id")
    op.drop_table("core_monitor_links")
    with op.batch_alter_table("core_monitor_objects", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_core_monitor_objects_origin"))
        batch_op.drop_index(batch_op.f("ix_core_monitor_objects_kind"))
    op.drop_table("core_monitor_objects")
