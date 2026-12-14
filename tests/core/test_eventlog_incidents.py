"""Incidents (flaskspark.core.eventlog.incidents, .topology, .maintenance, .actionrules): the topology from providers,
critical at once and related events as sub-events, the collection window, taking over waiting events, the resolved
message only after the checks («partly resolved» before), maintenance (held, released when over, nothing when
resolved meanwhile), the command line, NATS requests, the rules for the sources and events of unknown subjects as
before."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from flaskspark.core import eventlog, notify
from flaskspark.core.config import Config
from flaskspark.core.eventlog import (Event, actionrules, channels, incidents, maintenance, objects, subscriptions,
                                     topology)


class Fake(notify.NotificationChannel):
    kind, render_kind = "fake", "ntfy"

    def __init__(self):
        self.entries = []

    def deliver(self, entry, title=None):
        self.entries.append(entry)

    @property
    def titles(self):
        return [e["title"] for e in self.entries]


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "a key for the tests")


@pytest.fixture()
def tables(app):
    from flaskspark.core import db
    from flaskspark.core.models import (EventMaintenance, EventRow, MonitorLink, MonitorObject, NotifyChannel,
                                        NotifyRule, NotifySent)

    def clear():
        with db.for_module(db.CORE).session() as s:
            for model in (NotifyChannel, NotifyRule, NotifySent, EventRow, EventMaintenance, MonitorLink,
                          MonitorObject):
                s.execute(db.delete(model))
        topology.invalidate()

    clear()
    eventlog.store._last_prune = time.time()
    yield
    clear()


@pytest.fixture()
def fake(tables, monkeypatch):
    channel = Fake()
    monkeypatch.setitem(channels._kinds, "fake", channels.ChannelKind("fake", "Fake", build=lambda c: channel,
                                                                      render_kind="ntfy"))
    monkeypatch.setattr(subscriptions, "user_areas", lambda user_id, cfg=None, url=None: None)
    monkeypatch.setattr(objects, "_providers", {})
    monkeypatch.setattr(incidents, "_checks", [])
    for severity in (eventlog.CRITICAL, eventlog.WARNING, eventlog.INFO):
        subscribe(severity=severity)
    return channel


@pytest.fixture()
def graph(fake):
    """node1 with the guests web1 and db1, the container app on web1."""
    topology.register("test", lambda: {"web1": ["node1"], "db1": ["node1"], "app": ["web1"]})
    topology.refresh()


def subscribe(user_id: int = 1, **rule) -> None:
    found = subscriptions.channels_of(user_id)
    channel = found[0] if found else subscriptions.add_channel(user_id, "fake", "Phone")
    subscriptions.save_rule(user_id, {"channels": [channel.id], "resolved": True, **rule})


def ev(subject: str, severity=eventlog.WARNING, **kw) -> Event:
    data = {"source": "monitor", "type": "host.down", "subject": subject, "key": f"down:{subject}",
            "severity": severity, "title": "Not reachable"}
    return Event(**{**data, **kw})


def notifier(**eventlog_cfg) -> notify.Notifier:
    return notify.Notifier(Config({"eventlog": eventlog_cfg}), channels_=[], queue=False)


# --- topology ------------------------------------------------------------------------------------------------------
def test_the_topology_from_providers_normalized_and_transitive(fake, monkeypatch):
    topology.register("a", lambda: {"Web1.internal:9100": ["NODE1"], "app": ["web1"]})
    topology.register_normalizer(lambda name: name.split(":")[0].removesuffix(".internal"))
    monkeypatch.setattr(topology, "_normalizers", topology._normalizers[-1:])
    assert topology.refresh() == {"a": 2}
    assert topology.ancestors("APP") == {"web1", "node1"}
    assert topology.depends_on("web1.internal:9100", "node1")
    assert topology.related("node1", "app") and not topology.related("app", "db1")
    assert incidents.known("node1") and not incidents.known("printer")


def test_a_failing_provider_keeps_what_it_said(fake):
    answers = [{"web1": ["node1"]}]

    def provider():
        if not answers:
            raise ConnectionError("down")
        return answers.pop()

    topology.register("p", provider)
    topology.refresh()
    assert topology.refresh() == {"p": -1}
    assert topology.depends_on("web1", "node1")


# --- incidents -----------------------------------------------------------------------------------------------------
def test_critical_at_once_and_related_events_become_sub_events(graph):
    n = notifier()
    root = n.report(ev("node1", eventlog.CRITICAL)).event
    assert fake_titles() == ["[monitor] node1: Not reachable"]
    n.report(ev("web1", eventlog.CRITICAL))
    n.report(ev("app"))
    assert len(fake_titles()) == 1  # no message of their own
    assert sorted(e.subject for e in eventlog.children(root.id)) == ["app", "web1"]
    n.report(ev("printer"))  # not in the topology: at once, as before
    assert fake_titles()[-1] == "[monitor] printer: Not reachable"


def fake_titles():
    return [e["title"] for e in channels._kinds["fake"].build(None).entries]


def test_warnings_wait_for_the_window_and_go_out_as_one(graph):
    n = notifier(collect_seconds=120)
    t = time.time()
    n.report(ev("web1", ts=t))
    n.report(ev("app", ts=t + 5))
    assert fake_titles() == []
    assert incidents.tick(n, now=t + 60)["sent"] == 0
    assert incidents.tick(n, now=t + 121)["sent"] == 1
    entry = channels._kinds["fake"].build(None).entries[0]
    assert entry["title"] == "[monitor] web1: Not reachable" and "Affected: 1 (app)" in entry["message"]


def test_a_critical_event_in_an_open_window_sends_at_once(graph):
    n = notifier(collect_seconds=120)
    t = time.time()
    n.report(ev("web1", ts=t))
    n.report(ev("app", eventlog.CRITICAL, ts=t + 1))
    assert incidents.tick(n, now=t + 2)["sent"] == 1  # the next round, not after the window
    n.report(ev("db1", ts=t + 3))
    assert fake_titles() == ["[monitor] web1: Not reachable"]


def test_the_node_takes_over_its_waiting_guests(graph):
    n = notifier(collect_seconds=120)
    t = time.time()
    first = n.report(ev("web1", ts=t)).event
    n.report(ev("db1", ts=t + 1))
    node = n.report(ev("node1", eventlog.CRITICAL, ts=t + 2)).event
    assert fake_titles() == ["[monitor] node1: Not reachable"]
    assert "Affected: 2 (db1, web1)" in channels._kinds["fake"].build(None).entries[0]["message"]
    assert eventlog.get(first.id).parent_id == node.id
    assert incidents.tick(n, now=t + 200)["sent"] == 0  # the guests no longer wait


def test_resolved_before_its_window_tells_nobody(graph):
    n = notifier(collect_seconds=120)
    t = time.time()
    n.report(ev("web1", ts=t))
    n.resolve("monitor", "down:web1")
    assert incidents.tick(n, now=t + 200) == {"sent": 0, "released": 0, "verified": 0, "partly": 0, "given_up": 0}
    assert fake_titles() == []


def test_events_of_one_user_and_without_subject_go_out_at_once(graph):
    n = notifier(collect_seconds=120)
    n.report(ev("web1", user_id=1))
    n.report(ev("", key=None))
    assert len(fake_titles()) == 2


# --- resolved, with a check ----------------------------------------------------------------------------------------
def test_resolved_only_after_the_checks_pass(graph):
    up = {"web1": False}
    incidents.register_check(lambda event, kids: incidents.CheckResult(up["web1"], [] if up["web1"] else ["web1"]))
    n = notifier(verify_delay=60, verify_every=60)
    t = time.time()
    n.report(ev("web1", eventlog.CRITICAL))
    n.resolve("monitor", "down:web1")
    assert len(fake_titles()) == 1  # not yet
    assert incidents.tick(n, now=t + 61)["partly"] == 1
    assert fake_titles()[-1] == "[monitor] web1: Partly resolved: web1"
    assert "Not yet: web1" in channels._kinds["fake"].build(None).entries[-1]["message"]
    assert incidents.tick(n, now=t + 122)["partly"] == 0  # told once
    up["web1"] = True
    assert incidents.tick(n, now=t + 183)["verified"] == 1
    assert fake_titles()[-1].startswith("Resolved: ")


def test_a_check_is_given_up_after_its_hours(graph):
    incidents.register_check(lambda event, kids: incidents.CheckResult(False, ["web1"]))
    n = notifier(verify_delay=0, verify_hours=1)
    n.report(ev("web1", eventlog.CRITICAL))
    resolved = n.resolve("monitor", "down:web1")
    assert incidents.tick(n, now=resolved.resolved_ts + 3601)["given_up"] == 1
    assert eventlog.get(resolved.id).verify_state == incidents.GIVEN_UP


def test_checks_without_an_opinion_and_unknown_subjects_resolve_at_once(graph):
    incidents.register_check(lambda event, kids: None)
    n = notifier(verify_delay=0)
    n.report(ev("printer", eventlog.CRITICAL))
    n.resolve("monitor", "down:printer")
    assert fake_titles()[-1].startswith("Resolved: ")  # unknown subject: no check
    n.report(ev("web1", eventlog.CRITICAL))
    n.resolve("monitor", "down:web1")
    assert incidents.tick(n, now=time.time() + 1)["verified"] == 1


# --- maintenance ---------------------------------------------------------------------------------------------------
def test_maintenance_holds_and_what_is_still_open_comes_afterwards(graph):
    n = notifier(collect_seconds=0)
    t = time.time()
    m = maintenance.start("NODE1", 30, reason="kernel", by="test", now=t)
    assert maintenance.covering("app", now=t + 1).id == m.id
    n.report(ev("web1", eventlog.CRITICAL))
    n.report(ev("db1"))
    n.resolve("monitor", "down:db1")
    assert fake_titles() == []
    assert incidents.tick(n, now=t + 60)["released"] == 0
    assert incidents.tick(n, now=t + 31 * 60)["released"] == 1  # web1 still down; db1 came back meanwhile
    assert fake_titles() == ["[monitor] web1: Not reachable"]
    logged = [e.title for e in eventlog.query(source=maintenance.SOURCE)]
    assert logged == ["Maintenance of %(subject)s: %(minutes)s min"]


def test_maintenance_has_an_end_and_end_all(fake):
    with pytest.raises(maintenance.MaintenanceError):
        maintenance.start("node1", 0)
    with pytest.raises(maintenance.MaintenanceError):
        maintenance.start("node1", maintenance.MAX_MINUTES + 1)
    with pytest.raises(maintenance.MaintenanceError):
        maintenance.start(" ", 10)
    first = maintenance.start("node1", 10)
    maintenance.start("node2", 10)
    assert maintenance.end(first.id, by="me").ended_by == "me"
    assert maintenance.end(first.id) is None
    assert [m.subject for m in maintenance.end_all(by="nightly")] == ["node2"]
    assert maintenance.active() == []


def test_maintenance_requests_and_the_command_line(fake, capsys):
    from flaskspark.core import cli

    started = maintenance.answer({"op": "start", "subject": "node1", "minutes": 15, "by": "claude"})
    assert started["ok"] and started["maintenance"]["created_by"] == "claude"
    assert maintenance.answer({"op": "start", "subject": "node1"}) == {
        "ok": False, "error": "the duration is a number of minutes"}
    assert [m["subject"] for m in maintenance.answer({"op": "list"})["active"]] == ["node1"]
    assert maintenance.answer({"op": "nope"})["ok"] is False
    with pytest.raises(SystemExit) as code:
        cli.main(["maintenance", "list"])
    assert code.value.code == 0 and "node1 until" in capsys.readouterr().out
    with pytest.raises(SystemExit) as code:
        cli.main(["maintenance", "end", "--all", "--by", "test"])
    assert code.value.code == 0 and "1 ended." in capsys.readouterr().out
    with pytest.raises(SystemExit) as code:
        cli.main(["maintenance", "start", "node2", "20", "--reason", "update"])
    assert code.value.code == 0 and maintenance.active()[0].reason == "update"


def test_the_service_answers_maintenance_requests(fake):
    from flaskspark.core.services.notifications.service import NotificationsService

    class Msg:
        def __init__(self, data):
            self.data, self.reply, self.answer = data, "_INBOX.x", None

        async def respond(self, data):
            self.answer = json.loads(data)

    service = NotificationsService(nc=None, channels=[])
    msg = Msg(json.dumps({"op": "start", "subject": "node1", "minutes": 5}).encode())
    asyncio.run(service.on_maintenance(msg))
    assert msg.answer["ok"] and msg.answer["maintenance"]["subject"] == "node1"
    bad = Msg(b"[1]")
    asyncio.run(service.on_maintenance(bad))
    assert bad.answer == {"ok": False, "error": "bad request: a JSON object"}


# --- rules for the sources -----------------------------------------------------------------------------------------
def test_the_action_rules_per_source(fake):
    subscribe(source="securitycheck", type="security.alarm",
              actions={"security.shutdown": {"mode": "auto", "start": "22:00", "end": "07:00"}})
    subscribe(severity=eventlog.CRITICAL, type="host.down", actions={"ack": {"mode": "off"}})
    found = actionrules.snapshot()
    assert [r["actions"] for r in found["securitycheck"]] == [
        {"security.shutdown": {"mode": "auto", "start": "22:00", "end": "07:00"}}]  # no days: every day
    assert found[actionrules.ALL_SOURCES][0]["severity"] == eventlog.CRITICAL


def test_the_action_rules_go_into_the_bucket_when_changed(fake, monkeypatch):
    puts = []

    class KV:
        async def put(self, key, value):
            puts.append((key, json.loads(value)))

    class JS:
        async def key_value(self, bucket):
            assert bucket == actionrules.BUCKET
            return KV()

    class NC:
        def jetstream(self):
            return JS()

    monkeypatch.setattr(actionrules, "_published", {})
    subscribe(source="securitycheck", actions={"security.shutdown": {"mode": "auto"}})
    assert asyncio.run(actionrules.publish(NC())) == 2
    written = dict(puts)
    assert written["securitycheck"]["rules"][0]["source"] == "securitycheck"
    assert len(written[actionrules.ALL_SOURCES]["rules"]) == 3  # the base rules, without actions too
    assert asyncio.run(actionrules.publish(NC())) == 0  # unchanged
    from flaskspark.core import db
    from flaskspark.core.models import NotifyRule

    with db.for_module(db.CORE).session() as s:
        s.execute(db.delete(NotifyRule))
    assert asyncio.run(actionrules.publish(NC())) == 2 and all(p[1]["rules"] == [] for p in puts[-2:])
