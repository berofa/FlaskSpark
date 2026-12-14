"""#11: the monitored objects (flaskspark.core.eventlog.objects): a directory with kinds, keys, dependencies, checks
and providers; the topology and the jobs live in it; events belong to an object (by their subject) and an object
shared with a role makes its events visible to that role, beyond the areas."""

from __future__ import annotations

import time

import pytest

from flaskspark.core import db, eventlog, shares
from flaskspark.core.eventlog import jobs, objects, subscriptions, topology
from tests.core.sso import client_for, sso_app


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "a key for the tests")


@pytest.fixture()
def clean(app, monkeypatch):
    """Empty directory and log; no providers or normalizers of other tests."""
    from flaskspark.core.models import EventRow, MonitorLink, MonitorObject, Share

    monkeypatch.setattr(objects, "_providers", {})
    monkeypatch.setattr(topology, "_normalizers", [])

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (MonitorLink, MonitorObject, EventRow):
                s.execute(db.delete(model))
            with db.as_core(s):
                s.execute(db.delete(Share).where(Share.object_type == objects.SHARE_TYPE))
        objects.invalidate()

    clear()
    yield
    clear()


@pytest.fixture(scope="module")
def sso(app):
    with sso_app() as found:
        yield found


# --- the directory ---------------------------------------------------------------------------------------------------
def test_objects_by_hand(clean):
    node = objects.save({"key": " Node1 ", "kind": "host", "name": "Node 1"})
    web = objects.save({"key": "web1", "kind": "guest", "parents": ["node1"],
                        "checks": {"ping": {"enabled": True}}})
    assert (node.key, node.kind, node.name, node.origin, node.active) == ("node1", "host", "Node 1", "", True)
    assert objects.by_key("WEB1").parents == ["node1"] and objects.get(web.id).checks == {"ping": {"enabled": True}}
    assert web.name == "web1"  # without a name: the key
    with pytest.raises(objects.ObjectError):
        objects.save({"key": "", "kind": "host"})
    with pytest.raises(objects.ObjectError):
        objects.save({"key": "web1", "kind": "host"})  # the key exists
    with pytest.raises(objects.ObjectError):
        objects.save({"key": "db1", "kind": "guest", "parents": ["nowhere"]})
    with pytest.raises(objects.ObjectError):
        objects.save({"key": "db1", "kind": "nonsense"})
    with pytest.raises(objects.ObjectError):
        objects.save({"key": "web1", "parents": ["web1"]}, object_id=web.id)  # not its own parent
    kept = objects.save({"key": "web1", "kind": "guest", "name": "Web"}, object_id=web.id)  # left out: kept
    assert (kept.parents, kept.checks) == (["node1"], {"ping": {"enabled": True}})
    changed = objects.save({"key": "web1", "kind": "guest", "name": "Web", "parents": [], "checks": {}},
                           object_id=web.id)
    assert (changed.name, changed.parents, changed.checks) == ("Web", [], {})
    assert [o.key for o in objects.all()] == ["node1", "web1"] and [o.key for o in objects.all(kind="host")] == ["node1"]
    objects.delete(web.id)
    assert objects.by_key("web1") is None


def test_providers_find_objects_and_their_dependencies(clean):
    found = {"node1": {"kind": "host"}, "web1": {"kind": "guest", "name": "Web", "parents": ["node1"]}}
    objects.register_provider("pve", lambda: [{"key": k, **v} for k, v in found.items()])
    assert objects.refresh() == {"pve": 2}
    web = objects.by_key("web1")
    assert (web.kind, web.name, web.origin, web.parents, web.adopted) == ("guest", "Web", "pve", ["node1"], False)
    assert topology.depends_on("web1", "node1")
    # the provider no longer knows web1: its dependency goes, the object stays a while (its shares and checks)
    del found["web1"]
    objects.refresh()
    assert objects.by_key("web1").parents == [] and not topology.depends_on("web1", "node1")
    objects.refresh(now=time.time() + objects.FORGET_DAYS * 86400 + 60)
    assert objects.by_key("web1") is None and objects.by_key("node1") is not None
    # adopted: kept for good, the provider's name and kind no longer overwrite it
    objects.adopt(objects.by_key("node1").id)
    objects.save({"key": "node1", "kind": "host", "name": "Mine"}, object_id=objects.by_key("node1").id)
    found["node1"] = {"kind": "guest", "name": "Theirs"}
    objects.refresh()
    node = objects.by_key("node1")
    assert (node.name, node.kind, node.adopted) == ("Mine", "host", True)
    found.clear()
    objects.refresh(now=time.time() + objects.FORGET_DAYS * 86400 + 60)
    assert objects.by_key("node1") is not None
    # a provider that fails keeps what it said
    objects.register_provider("broken", lambda: 1 / 0)
    assert objects.refresh()["broken"] == -1


def test_the_dialog_keeps_the_providers_dependencies_apart(sso, clean):
    """Only the dependencies set by hand are edited (a provider's change when it says so); a check switched off without
    settings is not kept."""
    objects.register_provider("pve", lambda: [{"key": "web1", "kind": "guest", "parents": ["node1"]}])
    objects.refresh()
    objects.save({"key": "db1", "kind": "guest"})
    web = objects.by_key("web1")
    assert (web.parents, web.own_parents) == (["node1"], [])
    admin = client_for(sso, "admin")
    html = admin.get("/settings").get_data(as_text=True)
    form = html[html.index(f'id="object-dialog-{web.id}-form"'):]
    assert 'name="parents" label' in form and 'value=""' in form[form.index('name="parents"') - 200:form.index('name="parents"') + 400]
    assert admin.post("/settings/objects", json={"action": "save_object", "id": web.id, "key": "web1", "kind": "guest",
                                                 "parents": "db1", "check.http.enabled": False,
                                                 "check.ping.enabled": True}).status_code == 200
    web = objects.by_key("web1")
    assert (sorted(web.parents), web.own_parents) == (["db1", "node1"], ["db1"])
    assert web.checks == {"ping": {"enabled": True}}


def test_an_object_by_hand_is_not_taken_over_by_a_provider(clean):
    objects.save({"key": "node1", "kind": "host", "name": "Mine"})
    objects.register_provider("pve", lambda: [{"key": "web1", "kind": "guest", "parents": ["node1"]},
                                              {"key": "node1", "kind": "guest", "name": "Theirs"}])
    objects.refresh()
    node = objects.by_key("node1")
    assert (node.name, node.kind, node.origin) == ("Mine", "host", "")
    assert topology.depends_on("web1", "node1")  # its dependencies count all the same


def test_the_old_topology_providers_feed_the_directory(clean):
    topology.register("legacy", lambda: {"web1.internal": {"node1"}})
    topology.register_normalizer(lambda name: name.removesuffix(".internal"))
    assert topology.refresh() == {"legacy": 1}
    assert topology.depends_on("WEB1.internal", "node1") and topology.edges() == [("web1", "node1", "legacy")]
    assert objects.by_key("web1").origin == "legacy"


def test_an_object_switched_off_is_not_watched(clean):
    objects.save({"key": "node1", "kind": "host"})
    web = objects.save({"key": "web1", "kind": "guest", "parents": ["node1"], "checks": {"ping": {"enabled": True}}})
    objects.set_active(web.id, False)
    assert not topology.depends_on("web1", "node1") and objects.targets("ping") == []
    eventlog.report(eventlog.Event(source="monitor", type="host.down", subject="web1", title="Down"))
    assert eventlog.query()[0].object_id is None


# --- events --------------------------------------------------------------------------------------------------------
def test_an_event_belongs_to_the_object_of_its_subject(clean):
    topology.register_normalizer(lambda name: name.split(":")[0])
    web = objects.save({"key": "web1", "kind": "guest"})
    eventlog.report(eventlog.Event(source="monitor", type="host.down", subject="Web1:9100", title="Down", key="d"))
    eventlog.report(eventlog.Event(source="monitor", type="host.down", subject="other", title="Down"))
    by_subject = {e.subject: e.object_id for e in eventlog.query()}
    assert by_subject == {"Web1:9100": web.id, "other": None}


def test_an_object_shared_with_a_role_shows_its_events(sso, clean):
    users = sso.test_users
    game = objects.save({"key": "game1", "kind": "service"})
    infra = objects.save({"key": "node1", "kind": "host"})
    for subject in ("game1", "node1"):
        eventlog.report(eventlog.Event(source="monitor", type="host.down", subject=subject, title="Down",
                                       area="monitoring"))
    user_role = sso.test_roles["Users"]
    # only admins may share the application's objects
    with pytest.raises(shares.ShareError):
        shares.set_targets(objects.SHARE_TYPE, game.id, users["user"], {user_role: "read"})
    shares.set_targets(objects.SHARE_TYPE, game.id, users["admin"], {user_role: "read"})
    assert objects.readable(users["user"]) == {game.id} and objects.readable(users["admin"]) is None
    seen = eventlog.query(areas=["trading"], objects=objects.readable(users["user"]))
    assert [e.subject for e in seen] == ["game1"]
    allowed = subscriptions.user_areas(users["user"])
    events = {e.subject: e for e in eventlog.query()}
    assert subscriptions.visible(events["game1"], allowed, {game.id})
    assert not subscriptions.visible(events["node1"], allowed, {game.id})
    assert infra.id not in objects.readable(users["user"])


# --- jobs and checks -------------------------------------------------------------------------------------------------
def test_a_job_is_an_object_with_a_schedule(clean):
    jobs.set_schedule("backup", "nightly", "02:00", 30, "Nightly backup")
    job = objects.by_key("nightly")
    assert (job.kind, job.name) == ("job", "Nightly backup")
    assert job.checks["schedule"] == {"enabled": True, "source": "backup", "schedule": "02:00", "grace_minutes": 30,
                                      "since": job.checks["schedule"]["since"]}
    (seen,) = jobs.overview()
    assert (seen.source, seen.subject, seen.schedule, seen.grace_minutes, seen.label) == (
        "backup", "nightly", "02:00", 30, "Nightly backup")
    jobs.set_schedule("backup", "nightly")  # all empty: the schedule goes, and the job (by hand, nothing else)
    assert objects.by_key("nightly") is None and jobs.overview() == []


def test_the_targets_of_a_check_for_prometheus(clean):
    objects.save({"key": "node1", "kind": "host", "name": "Node 1",
                  "checks": {"ping": {"enabled": True, "target": "10.0.0.5"}}})
    objects.save({"key": "web1", "kind": "guest", "checks": {"ping": {"enabled": False}}})
    objects.save({"key": "db1", "kind": "guest", "parents": ["node1"], "checks": {"ping": {"enabled": True}}})
    assert objects.targets("ping") == [
        {"targets": ["db1"], "labels": {"object": "db1", "kind": "guest", "name": "db1", "parent": "node1"}},
        {"targets": ["10.0.0.5"], "labels": {"object": "node1", "kind": "host", "name": "Node 1", "parent": ""}},
    ]


# --- the page ------------------------------------------------------------------------------------------------------
def test_the_settings_tab_objects(sso, clean):
    admin = client_for(sso, "admin")

    def post(**body):
        return admin.post("/settings/objects", json=body)

    assert post(action="save_object", key="node1", kind="host", name="Node 1").status_code == 200
    assert post(action="save_object", key="web1", kind="guest", parents="node1",
                **{"check.ping.enabled": True, "check.ping.target": "10.0.0.9"}).status_code == 200
    web = objects.by_key("web1")
    assert web.parents == ["node1"] and web.checks["ping"] == {"enabled": True, "target": "10.0.0.9"}
    assert post(action="save_object", key="web1", kind="nonsense").status_code == 400
    assert post(action="set_active", id=web.id, active=False).status_code == 200
    assert not objects.get(web.id).active
    html = admin.get("/settings").get_data(as_text=True)
    panel = html[html.index('name="objects"'):]
    assert f'data-object-row="{web.id}"' in panel and 'id="object-dialog-new"' in panel
    assert "<ui-share-dialog" in panel and "data-object-share" in panel
    assert post(action="delete_object", id=web.id).status_code == 200 and objects.by_key("web1") is None
    assert client_for(sso, "user").post("/settings/objects", json={"action": "delete_object", "id": 1}).status_code in (
        302, 403)


# --- the migration ---------------------------------------------------------------------------------------------------
def test_the_migration_moves_the_topology_and_the_jobs(tmp_path):
    """core_event_topology and core_event_jobs become objects, links and schedule checks; the events get their
    object."""
    import sqlite3

    from alembic import command

    from flaskspark.core.config import Config
    from flaskspark.core.db import migrations

    url = f"sqlite:///{tmp_path / 'app.db'}"
    cfg = Config({"app": {"name": "fsdemo"}, "auth": "none", "backup": {"dir": str(tmp_path / "backups")}})
    command.upgrade(migrations.alembic_config(cfg, url), "a7c2e9d4b1f3")
    con = sqlite3.connect(tmp_path / "app.db")
    con.executemany("INSERT INTO core_event_topology (child, parent, origin, updated) VALUES (?, ?, ?, 1)",
                    [("web1", "node1", "proxmox"), ("komodo", "node1", "komodo"), ("komodo", "node2", "komodo")])
    con.execute("INSERT INTO core_event_jobs (source, subject, schedule, grace_minutes, label, updated, updated_by) "
                "VALUES ('homelab', 'Claude-Sync', '04:30', 60, 'Claude sync', 5, '1')")
    con.execute("INSERT INTO core_events (id, ts, last_ts, count, source, type, subject, severity, suggested, status, "
                "title, summary, params, details, links, actions, data, verify_state) VALUES ('e1', 1, 1, 1, 'x', "
                "'host.down', 'WEB1', 'warning', 'warning', 'none', 'Down', '', '{}', '[]', '[]', '[]', '{}', '')")
    con.commit()
    con.close()
    migrations.upgrade(cfg, url, backup_first=False)
    con = sqlite3.connect(tmp_path / "app.db")
    rows = {r[1]: r for r in con.execute("SELECT id, key, kind, name, origin, adopted, active, checks "
                                         "FROM core_monitor_objects")}
    assert set(rows) == {"web1", "node1", "node2", "komodo", "claude-sync"}
    assert rows["web1"][4] == "proxmox" and rows["claude-sync"][2:5] == ("job", "Claude sync", "")
    assert '"schedule": "04:30"' in rows["claude-sync"][7] and '"source": "homelab"' in rows["claude-sync"][7]
    links = {(c, p, o) for c, p, o in con.execute(
        "SELECT c.key, p.key, l.origin FROM core_monitor_links l JOIN core_monitor_objects c ON c.id = l.child_id "
        "JOIN core_monitor_objects p ON p.id = l.parent_id")}
    assert links == {("web1", "node1", "proxmox"), ("komodo", "node1", "komodo"), ("komodo", "node2", "komodo")}
    assert con.execute("SELECT object_id FROM core_events WHERE id = 'e1'").fetchone() == (rows["web1"][0],)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not {"core_event_topology", "core_event_jobs"} & tables
    con.close()
    assert migrations.differences(cfg, url) == {}
